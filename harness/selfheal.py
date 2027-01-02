"""selfheal: the self-monitor loop for memory and disk thrash (work item 2690).

User 12-30: "I am spending too much time reviewing dev ops optimization and resolving thrashing. I need you to self
monitor better." The harness detects the thrash, asks the owner, and then asks its coordinator (the harness agent of
this machine, me()). The user gets only the sudo request of 6, as one line (work item 3012).

Where it runs: in the uptime monitor (discord-agent-uptime.service, harness/uptime.py), as diskcare and memmon do. That
service runs always, also while the bot is down, and memmon there writes data/health.json every few seconds with the
top IO users and their owners (iomon). This loop reads that file, so it does not walk /proc a second time for IO.

Every TICK_S (120 s):
1. Pressure: its own pressure.sample() pair over the tick, and the thresholds of the governor (heavy_gov.profile(),
   compute-bound: IO PSI some avg60 > 30 %, memory PSI > 10 %, swap > 20 MB/s, a disk saturated). An episode starts
   at the first reason and ends when all numbers are below their resume levels (pressure.not_calm empty).
2. "Heavy pauses do not help": the governor has no candidate left to pause (heavy_gov.candidates is empty: all
   pausable heavy jobs are paused, or no running heavy job causes a real share of the disk load, or each one had its
   pause and runs again, #2724). While the governor can still pause a heavy job, the loop waits.
3. Culprits (not heavy jobs: the governor handles those): for disk reasons, the IO users of data/health.json (process
   lines and the leaf cgroups of an aggregate line); for memory or swap reasons, the leaf cgroups with the most anon
   memory + swap (memory.stat anon, memory.swap.current). A culprit must show in at least SEEN_MIN ticks of the
   episode.
4. Owner of a culprit (owner_of), the first that is known: its agent scope or the agent that started it (owners.owner
   text); the agent that linked the unit to a work item (`wl link N --unit U`, the parent agent of a subagent); a rule
   of data/heavy/selfheal_owners.json ({"rules": [{"match": regex, "worker": w}]}; the regex is matched to the unit or
   container name and to the command); the owner of the work item whose number is in the name (sub2830-pcseries,
   om360-proof-2914, pf-reredact-2145-w0: item_numbers, ItemOwners; only a claimed item, or a blocked item of an agent
   that still exists); a general name rule (DEFAULT_RULES). A culprit with no owner is only listed.
5. When the episode is over the profile for HOLD_S (15 min) and heavy pauses do not help: ONE `wl send` per owner with
   all its culprits, the numbers and the ask (cut memory or IO, move it under heavy, or pause it). At most one message
   per owner per cause (io, mem) per RATE_S (6 h).
6. Escalation: ESCALATE_S (2 h) after the first owner message, if the episode is still over the profile, one action.
   Never a Discord post. At most one escalation per RATE_S.
   - The safe tuning is not applied yet: the bundled root script (scripts/disk-tuning/apply-recommended.sh) needs sudo,
     so the user gets one `wl block` (sudo_request): of ITEM (2690) while that item is not done, else of a separate
     item with the title sudo_title(). While that separate item waits for the user, no second request is made.
   - Else: one `wl send` to the coordinator, me(), about the top culprit: unit, owner, measured use, pressure and the
     possible stop command. The coordinator decides. A stop of a unit is never a request to the user.
   The worklog does not deliver a message of an agent to itself. So a message to me() is sent as harness@<machine>
   (sender()).

7. Containers (work item 2798, heavy_gov.check_containers): it continues the containers that heavy stopped (SIGSTOP)
   and did not continue: the heavy process ended hard, or the SIGCONT failed. A running container with cgroup.freeze
   = 1 that docker does not see as paused hangs, and only root can thaw it: one `wl send` to its owner (the owner of
   the heavy job, else owner_of), or to the coordinator when it has no owner.

The loop never stops, pauses or freezes a unit itself. Except for the SIGCONT of 7, it only measures, logs and sends
worklog messages.

State: data/heavy/selfheal.json. Log: data/heavy/selfheal.jsonl (detect, send, escalate = to the coordinator,
block = the sudo request to the user, calm). `heavy status`
shows status_lines(). SELFHEAL_MODE (environment or data/heavy/overrides.json): on (default) | dry (log, no message)
| off.

CLI: python -m harness.selfheal status | check   (check: one dry tick now with a 10 s sample, as if the hold had passed;
     it sends nothing and changes no state)
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sys
import time
from pathlib import Path

from . import config, pressure

log = logging.getLogger("selfheal")

TICK_S = 120.0
HOLD_S = 15 * 60.0  # over the profile this long (and heavy pauses do not help) before an owner message
RATE_S = 6 * 3600.0  # one message per owner per cause; one escalation
ESCALATE_S = 2 * 3600.0  # after the first owner message, if still over
SEEN_MIN = 2  # a culprit must be seen in this many ticks of the episode
TOP_N = 3  # culprits per cause
HEALTH_MAX_AGE = 120.0  # data/health.json older than this is not used
MIN_IO_MBS = 2.0  # an IO culprit reads + writes at least this
MIN_MEM_MIB = 1024  # a memory culprit holds at least this much anon + swap
ITEM = int(os.environ.get("SELFHEAL_ITEM", "2690"))
REPO = Path(__file__).resolve().parent.parent
APPLY_SCRIPT = REPO / "scripts" / "disk-tuning" / "apply-recommended.sh"
CG_ROOT = Path("/sys/fs/cgroup")
MODES = ("on", "dry", "off")

# (regex on the unit or container name, or on the command; worker; "{host}" is this machine)
DEFAULT_RULES: list[tuple[str, str]] = [
    (r"^(pf-|placeframe|image-access|minio)", "placeframe@{host}"),
    (r"rs-testenv|RemoteSupportLiveKit|GradleDaemon|org\.gradle", "ci-remotesupportlivekit@gx10-645d"),
    (r"^rs-", "ci-remotesupportlivekit@gx10-645d"),
    (r"^audio-context", "audio-context@{host}"),
]
_AGENT_TEXT = re.compile(r"(?:^|started by )agent (.+?)(?:,|$)")
_CONTAINER_TEXT = re.compile(r"^container (\S+)")
_SUB = re.compile(r"/sub-[^/]+$")
# A work item number in a unit name is one whole part of the name: "2914", "2914b", "sub2830", "wi-3012". Not the digits
# in a hash (418bad1c), a date, a uuid, or the pid at the end of a scope name (pf-frames-light-10348.scope).
_NOT_ITEM = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|(?<!\d)20\d\d[-_]?[01]\d[-_]?[0-3]\d(?!\d)", re.I)
_ITEM_PART = re.compile(r"(sub|wi|wt|pf|item|task|issue)(\d{3,5})[a-z]?|(\d{4,5})[a-z]?", re.I)
_NUMBER_OF = {"rtx", "gtx", "port", "pid"}  # the number after one of these parts is not a work item
_ITEM_LINE = re.compile(r"^#(\d+)\s+p\d+\s+(\w+)\s+([\w.-]+@[\w-]+(?:/\S+)?)\s", re.M)  # an agent, not a person's mail


def host() -> str:
    return socket.gethostname().split(".")[0]


def slug(name: str) -> str:
    """The worklog name part of an instance name (as bot._slug): "harness 2" -> "harness-2"."""
    return re.sub(r"[^a-z0-9-_]", "-", name.lower()).strip("-") or "agent"


def state_path() -> Path:
    return config.DATA_DIR / "heavy" / "selfheal.json"


def log_path() -> Path:
    return config.DATA_DIR / "heavy" / "selfheal.jsonl"


def rules_path() -> Path:
    return config.DATA_DIR / "heavy" / "selfheal_owners.json"


def mode() -> str:
    from . import heavy
    v = heavy.override("SELFHEAL_MODE") or os.environ.get("SELFHEAL_MODE") or "on"
    v = str(v).strip().lower()
    return v if v in MODES else "on"


# ------------------------------------------------------------- state and log
def load() -> dict:
    try:
        st = json.loads(state_path().read_text())
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def save(st: dict) -> None:
    p = state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(st))
        os.replace(tmp, p)
    except OSError as e:
        log.warning("selfheal: can't write %s: %s", p, e)


def write_log(event: str, now: float | None = None, **kw) -> None:
    try:
        log_path().parent.mkdir(parents=True, exist_ok=True)
        with log_path().open("a") as f:
            f.write(json.dumps({"ts": round(time.time() if now is None else now, 1), "event": event, **kw}) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------- culprits
def _leaf(cg: str) -> str:
    return cg.rstrip("/").rsplit("/", 1)[-1].replace("\\x2d", "-")


def name_of(cgroup: str, owner_text: str = "") -> str:
    """A short stable name of a culprit: the container name, else the unit (leaf cgroup) name."""
    m = _CONTAINER_TEXT.match(owner_text or "")
    return m.group(1) if m else _leaf(cgroup)


def is_heavy(cgroup: str, owner_text: str = "") -> bool:
    return bool(re.search(r"/heavy-[a-z0-9-]+-\d+\.scope$", cgroup or "")) or (owner_text or "").startswith("heavy ")


def io_culprits(health: dict) -> list[dict]:
    """The non-heavy IO users of a data/health.json state, biggest first: process lines and the leaf cgroups of an
    aggregate line. [{"key", "cgroup", "owner_text", "kind": "io", "mbs", "text", "pid", "cmd"}]"""
    out: dict[str, dict] = {}

    def add(cg, owner_text, rd, wr, device, pid=None, cmd="", swap=0.0):
        if not cg or is_heavy(cg, owner_text):
            return
        mbs = (rd or 0) + (wr or 0) + (swap or 0)
        if mbs < MIN_IO_MBS:
            return
        key = name_of(cg, owner_text)
        nums = [f"{k} {v:.0f} MB/s" for k, v in (("read", rd), ("write", wr), ("swap", swap)) if (v or 0) >= 0.5]
        text = ", ".join(nums) + (f" on {device}" if device else "")
        old = out.get(key)
        if old is None or mbs > old["mbs"]:
            out[key] = {"key": key, "cgroup": cg, "owner_text": owner_text or "", "kind": "io", "mbs": round(mbs, 1),
                        "text": text, "pid": pid, "cmd": (cmd or "")[:120]}

    for u in health.get("top_io") or []:
        if u.get("pid"):
            add(u.get("cgroup"), u.get("owner"), u.get("read_mbs"), u.get("write_mbs"), u.get("device"),
                u.get("pid"), u.get("cmd"))
        for lf in u.get("leaves") or []:
            add(lf.get("cgroup"), lf.get("owner"), lf.get("read_mbs"), lf.get("write_mbs"), u.get("device"),
                lf.get("pid"), "", (lf.get("swap_out_mbs") or 0) + (lf.get("swap_in_mbs") or 0))
    return sorted(out.values(), key=lambda c: -c["mbs"])


def _int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def mem_leaves(root: Path = CG_ROOT) -> list[dict]:
    """[{"cgroup", "anon_mib", "swap_mib"}] of the leaf cgroups (services, scopes) with memory.stat."""
    out = []
    for dirpath, dirs, files in os.walk(root):
        if dirs or "memory.stat" not in files:
            continue
        anon = None
        try:
            for line in Path(dirpath, "memory.stat").read_text().splitlines():
                if line.startswith("anon "):
                    anon = int(line.split()[1])
                    break
        except (OSError, ValueError):
            continue
        swap = _int(Path(dirpath, "memory.swap.current")) or 0
        if anon is None:
            continue
        out.append({"cgroup": dirpath[len(str(root)):] or "/", "anon_mib": anon >> 20, "swap_mib": swap >> 20})
    return out


def mem_culprits(leaves: list[dict], owner_text=None) -> list[dict]:
    """The non-heavy leaf cgroups with the most anon memory + swap (MIN_MEM_MIB or more), biggest first."""
    out = []
    for lf in leaves:
        cg = lf["cgroup"]
        total = lf["anon_mib"] + lf["swap_mib"]
        if total < MIN_MEM_MIB or is_heavy(cg):
            continue
        who = owner_text(cg) if owner_text else ""
        if is_heavy(cg, who):
            continue
        out.append({"key": name_of(cg, who), "cgroup": cg, "owner_text": who, "kind": "mem", "mib": total,
                    "text": f"{lf['anon_mib'] / 1024:.1f} GB in RAM (anon), {lf['swap_mib'] / 1024:.1f} GB in swap",
                    "pid": None, "cmd": ""})
    return sorted(out, key=lambda c: -c["mib"])


# ------------------------------------------------------------- owners
def load_rules() -> list[tuple[str, str]]:
    rules = []
    try:
        for r in json.loads(rules_path().read_text()).get("rules", []):
            if r.get("match") and r.get("worker"):
                rules.append((str(r["match"]), str(r["worker"])))
    except (OSError, ValueError, AttributeError):
        pass
    return rules + DEFAULT_RULES


def parent_worker(w: str) -> str:
    """placeframe@m/sub-2655 -> placeframe@m: subagents end; the parent reads its inbox."""
    return _SUB.sub("", w)


def item_numbers(key: str) -> list[int]:
    """The possible work item numbers in a unit or container name, the surest first ("sub2830" before "2145")."""
    name = re.sub(r"[-_]\d+\.scope$", "", key)  # a scope name ends with a pid
    parts = re.split(r"[^A-Za-z0-9]+", _NOT_ITEM.sub(" ", re.sub(r"\.(service|scope)$", "", name)))
    marked, bare = [], []
    for before, part in zip([""] + parts, parts):
        m = _ITEM_PART.fullmatch(part)
        if m and before.lower() not in _NUMBER_OF:
            (marked if m.group(1) else bare).append(int(m.group(2) or m.group(3)))
    return list(dict.fromkeys(marked + bare))


class ItemOwners:
    """num -> the worker that holds work item num, or None. It reads the worklog only when a name has a number: one
    `wl list` (the items that are not done or dropped), and one `wl workers` for a blocked item. Make one per tick."""

    def __init__(self, machine: str, wl=None):
        self.machine, self.wl = machine, wl
        self.items: dict[int, tuple[str, str]] | None = None
        self.workers: set[str] | None = None

    def _read(self, cmd: str) -> str:
        from . import agentmail_bridge
        try:
            ok, text = (self.wl or agentmail_bridge.http_wl)([cmd, "--as", me(self.machine)], 60.0)
            return text if ok else ""
        except Exception:  # noqa: BLE001  the worklog may be down: no owner from a number
            return ""

    def __call__(self, num: int) -> str | None:
        if self.items is None:
            self.items = {int(n): (status, owner) for n, status, owner in _ITEM_LINE.findall(self._read("list"))}
        status, owner = self.items.get(num, ("", ""))
        if status == "claimed":
            return owner
        if status != "blocked":
            return None
        if self.workers is None:  # `wl workers` leaves out the agents that are gone
            self.workers = set(re.findall(r"^\s+(\S+@\S+)\s+(?:active|stale)\s", self._read("workers"), re.M))
        return owner if parent_worker(owner) in self.workers else None


def owner_of(c: dict, links: dict[str, dict], rules: list[tuple[str, str]], machine: str,
             items=None) -> tuple[str | None, str]:
    """(worker, how) of a culprit: the agent (owners text), the unit's live worklog link, a rule of the rules file, the
    work item number in the name (items: an ItemOwners), or a general name rule (DEFAULT_RULES)."""
    m = _AGENT_TEXT.search(c.get("owner_text") or "")
    if m:
        return f"{slug(m.group(1))}@{machine}", "agent scope"
    unit = re.sub(r"\.(service|scope)$", "", c["key"])
    for name in (unit, unit.split("@")[0]):
        lk = links.get(name)
        if lk:
            return parent_worker(lk["by"]), f"wl link #{lk['task']}"

    def by_rule(some):
        for rx, w in some:
            try:
                if re.search(rx, unit) or (c.get("cmd") and re.search(rx, c["cmd"])):
                    return w.replace("{host}", machine), f"rule {rx}"
            except re.error:
                continue
        return None

    found = by_rule(r for r in rules if r not in DEFAULT_RULES)
    if found:
        return found
    for num in item_numbers(c["key"]) if items else ():
        w = items(num)
        if w:
            return parent_worker(w), f"work item #{num} in the name"
    return by_rule(r for r in rules if r in DEFAULT_RULES) or (None, "no owner found")


def unit_links(machine: str, wl=None) -> dict[str, dict]:
    """{unit name: {"by", "task"}} of the live unit links (`wl link N --unit U`) of this machine."""
    from . import agentmail_bridge
    wl = wl or agentmail_bridge.http_wl
    try:
        ok, text = wl(["links", "--kind", "unit", "--hours", "720", "--json", "--as", me(machine)], 60.0)
        rows = json.loads(text) if ok else []
    except Exception:  # noqa: BLE001  the worklog may be down: no links
        return {}
    out = {}
    for r in rows:
        if r.get("end") is None and r.get("machine") in (machine, None) and r.get("target"):
            out[str(r["target"]).removesuffix(".service")] = {"by": r.get("by", ""), "task": r.get("task")}
    return out


def me(machine: str) -> str:
    """The harness agent of this machine (the instance that works in the harness repo): the loop sends as it."""
    try:
        for inst in json.loads((config.DATA_DIR / "instances.json").read_text()).values():
            wd = inst.get("workdir") or inst.get("cwd") or ""
            if wd and Path(wd).resolve() == REPO.resolve() and not inst.get("stopped"):
                return f"{slug(inst.get('name', 'harness'))}@{machine}"
    except (OSError, ValueError, AttributeError):
        pass
    return f"harness@{machine}"


def sender(to: str, machine: str) -> str:
    """The name to send as. The worklog service does not deliver a message of an agent to itself or to its subagent, so
    a message to me() goes out as harness@<machine>, as in rogue.py."""
    mine = me(machine)
    return f"harness@{machine}" if to.split("/")[0] == mine else mine


# ------------------------------------------------------------- the decision (pure)
def cause_of(reasons: list[dict]) -> set[str]:
    """{"io", "mem"}: disk reasons (IO PSI, a saturated disk) and memory reasons (memory PSI, swap)."""
    kinds = {r["kind"] for r in reasons}
    return ({"io"} if kinds & {"io", "disk"} else set()) | ({"mem"} if kinds & {"mem", "swap"} else set())


def tuned(root: Path = Path("/")) -> bool:
    """True when the safe root tuning of apply-recommended.sh is in place (zswap on, swappiness <= 10)."""
    try:
        z = (root / "sys/module/zswap/parameters/enabled").read_text().strip()
        sw = int((root / "proc/sys/vm/swappiness").read_text().strip())
        return z in ("Y", "1") and sw <= 10
    except (OSError, ValueError):
        return False


def step(st: dict, now: float, reasons: list[dict], busy: list[dict], heavy_left: bool, culprits: list[dict],
         summary: str, is_tuned: bool, machine: str) -> tuple[dict, list[dict]]:
    """One tick. Returns (the new state, the actions: {"do": "send", "to", "cause", "text", "culprits"} |
    {"do": "escalate", "to", "text"} (to the coordinator) | {"do": "block", "text"} (sudo, to the user) |
    {"do": "log", "event", ...})."""
    st = json.loads(json.dumps(st or {}))
    acts: list[dict] = []
    ep = st.get("episode")
    st["last"] = {"ts": now, "summary": summary, "reasons": [r["text"] for r in reasons], "heavy_left": heavy_left}
    if ep is None:
        if not reasons:
            return st, acts
        ep = st["episode"] = {"since": now, "seen": {}, "first_msg": None, "escalated": None, "asked": {}}
        acts.append({"do": "log", "event": "detect", "reasons": [r["text"] for r in reasons], "summary": summary})
    elif not reasons and not busy:
        acts.append({"do": "log", "event": "calm", "over_min": round((now - ep["since"]) / 60),
                     "asked": sorted(ep.get("asked", {})), "escalated": bool(ep.get("escalated"))})
        st["last_episode"] = {**{k: ep.get(k) for k in ("since", "first_msg", "escalated", "asked")}, "end": now}
        st["episode"] = None
        return st, acts
    if not reasons:
        return st, acts  # between the levels: the episode goes on, no new action
    causes = cause_of(reasons)
    for c in culprits:
        if c["kind"] in causes:
            s = ep["seen"].setdefault(c["key"], 0)
            ep["seen"][c["key"]] = s + 1
    held = now - ep["since"] >= HOLD_S
    ep["culprits"] = [{k: c.get(k) for k in ("key", "kind", "text", "owner", "how")}
                      for c in culprits if c["kind"] in causes][:TOP_N * 2]
    if not held or heavy_left:
        ep["waits"] = "hold" if not held else "the governor can still pause a heavy job"
        return st, acts
    ep["waits"] = None
    by_owner: dict[tuple[str, str], list[dict]] = {}
    for cause in sorted(causes):
        picked = [c for c in culprits if c["kind"] == cause and ep["seen"].get(c["key"], 0) >= SEEN_MIN][:TOP_N]
        for c in picked:
            if c.get("owner"):
                by_owner.setdefault((c["owner"], cause), []).append(c)
    sent = st.setdefault("sent", {})
    for (owner, cause), cs in sorted(by_owner.items()):
        key = f"{owner}|{cause}"
        if sent.get(key) is not None and now - float(sent[key]) < RATE_S:
            if not ep["asked"].get(key):
                ep["asked"][key] = sent[key]  # asked in an earlier episode: the 2 h start now, not at that time
                ep["first_msg"] = ep["first_msg"] or now
            continue
        sent[key] = now
        ep["asked"][key] = now
        ep["first_msg"] = ep["first_msg"] or now
        acts.append({"do": "send", "to": owner, "cause": cause, "culprits": [c["key"] for c in cs],
                     "text": message(owner, cause, cs, reasons, summary, now - ep["since"], machine)})
    last_esc = st.get("escalated")
    if ep["first_msg"] is not None and now - ep["first_msg"] >= ESCALATE_S and ep.get("escalated") is None \
            and (last_esc is None or now - float(last_esc) >= RATE_S):
        top = next((c for cause in sorted(causes) for c in culprits
                    if c["kind"] == cause and ep["seen"].get(c["key"], 0) >= SEEN_MIN), None)
        owners_asked = sorted({k.split("|")[0] for k in ep["asked"]})
        if not is_tuned:
            act = {"do": "block", "text": sudo_text(summary, now - ep["since"], owners_asked, machine)}
        elif top:
            asked = ep["asked"].get(f"{top.get('owner')}|{top['kind']}")
            act = {"do": "escalate", "to": me(machine), "culprits": [top["key"]],
                   "text": escalation(top, None if asked is None else now - float(asked), summary, now - ep["since"],
                                      owners_asked, machine)}
        else:
            act = None
        if act:
            ep["escalated"] = st["escalated"] = now
            ep["escalated_to"] = act.get("to") or "the user"
            acts.append(act)
    return st, acts


def message(owner: str, cause: str, cs: list[dict], reasons: list[dict], summary: str, over_s: float,
            machine: str) -> str:
    what = "disk IO" if cause == "io" else "memory and swap"
    lines = [f"Self-heal loop (#{ITEM}) on {machine}: the node is over the compute-bound profile for "
             f"{over_s / 60:.0f} min ({'; '.join(r['text'] for r in reasons)}). Now: {summary}. The governor "
             f"has no more heavy job to pause that causes this, and the pressure stays. Your units below are top {what} "
             f"users:"]
    for c in cs:
        pid = f" (pid {c['pid']}: {c['cmd'][:80]})" if c.get("pid") and c.get("cmd") else ""
        lines.append(f"- {c['key']}: {c['text']}{pid}")
    if cause == "io":
        ask = ("Please cut the disk IO of these units now: pause them until `heavy status` says calm, run them under "
               "`heavy --disk hdd -- <command>` (or --disk nvme) so the governor pauses them, or read less at a time.")
    else:
        ask = ("Please cut the memory of these units now: set a lower MemoryMax (or `docker update --memory`), stop idle "
               "daemons, or run them under `heavy` with --mem so they start only when they fit in RAM.")
    lines.append(ask + f" Reply to {me(machine)} with what you did. The loop asks you about this cause at most "
                 f"once in {RATE_S / 3600:.0f} h; if the pressure stays {ESCALATE_S / 3600:.0f} h, it asks the "
                 f"coordinator to decide about a stop.")
    return "\n".join(lines)


def _tail(summary: str, over_s: float, asked: list[str]) -> str:
    return (f" Pressure {over_s / 3600:.1f} h over the compute-bound profile ({summary}); owners asked: "
            f"{', '.join(asked) or 'none'}.")


def sudo_text(summary: str, over_s: float, asked: list[str], machine: str) -> str:
    """The one-line sudo request to the user: the bundled root script."""
    return (f"Needs user OK: on {machine} run: `sudo bash {APPLY_SCRIPT}` (zswap on, dirty limits 256M/1G, "
            f"swappiness 10, journald 1G, old snap revisions removed; undo: same command with `undo`)."
            + _tail(summary, over_s, asked))


def escalation(top: dict, asked_s: float | None, summary: str, over_s: float, asked: list[str], machine: str) -> str:
    """The message to the coordinator about the top culprit. asked_s: seconds since its owner was asked, or None."""
    if _CONTAINER_TEXT.match(top.get("owner_text") or ""):
        cmd = f"docker stop {top['key']}"
    else:
        cmd = f"systemctl --user stop {top['key']}"
    who = f"owner {top['owner']}" if top.get("owner") else "no known owner"
    when = "not asked about this" if asked_s is None else f"asked {asked_s / 3600:.1f} h ago"
    return (f"Self-heal loop (#{ITEM}) on {machine}: the pressure stays. Top user now: {top['key']} ({who}, {when}): "
            f"{top['text']}." + _tail(summary, over_s, asked)
            + f" You decide; do not send this to the user. Compare the use of the unit with the pressure first, and "
              f"ask the owner for its state. Possible command: `{cmd}`.")


# ------------------------------------------------------------- the loop
def health_state(now: float) -> dict:
    try:
        h = json.loads((config.DATA_DIR / "health.json").read_text())
        return h if now - float(h.get("ts") or 0) <= HEALTH_MAX_AGE else {}
    except (OSError, ValueError):
        return {}


def heavy_can_pause() -> bool:
    """True while the governor still has a heavy job it may pause (then the loop waits for it)."""
    from . import heavy, heavy_gov
    if heavy_gov.mode() != "compute-bound":
        return False
    try:
        return bool(heavy_gov.candidates(heavy.holders(), heavy_gov.load()))
    except Exception:  # noqa: BLE001
        return False


def gather(prev: dict, cur: dict, now: float, machine: str, wl=None) -> dict:
    """The readings of one tick (impure: /proc, cgroups, data/health.json, the worklog links)."""
    from . import heavy_gov
    p = heavy_gov.profile()
    n = pressure.numbers(prev, cur)
    reasons, busy = pressure.over_reasons(n, p), pressure.not_calm(n, p)
    culprits: list[dict] = []
    if reasons:
        causes = cause_of(reasons)
        if "io" in causes:
            culprits += io_culprits(health_state(now))[:TOP_N * 2]
        if "mem" in causes:
            ctx = None
            try:
                from . import owners
                ctx = owners.Context()
                text = lambda cg: owners.owner(0, ctx, cg)  # noqa: E731
            except Exception:  # noqa: BLE001
                text = None
            culprits += mem_culprits(mem_leaves(), text)[:TOP_N * 2]
        links = unit_links(machine, wl) if culprits else {}
        rules, items = load_rules(), ItemOwners(machine, wl)
        for c in culprits:
            c["owner"], c["how"] = owner_of(c, links, rules, machine, items)
    return {"numbers": n, "reasons": reasons, "busy": busy, "culprits": culprits,
            "heavy_left": heavy_can_pause() if reasons else False, "summary": pressure.summary(n)}


def sudo_title(machine: str) -> str:
    return f"Self-heal on {machine}: one sudo command waits for the user"


def sudo_request(text: str, machine: str, wl) -> tuple[bool, str]:
    """Ask the user for the sudo command of `text` with one `wl block`. `wl block` of a done item works, but it opens
    the finished item again and replaces its result. So when ITEM is done, the request goes to a separate item: the one with
    sudo_title() that is not done, else a new one. If that item is blocked already, the request waits there."""
    as_ = ["--as", me(machine)]
    ok, res = wl(["list", *as_], 60.0)
    if not ok:
        return False, f"wl list: {res}"  # without the list, a new item could be a duplicate
    live = {int(m.group(1)): m for m in re.finditer(r"^#(\d+)\s+p\d+\s+(\w+)\s.*$", res, re.M)}
    num = next((n for n, m in live.items() if sudo_title(machine) in m.group(0)), None)
    if num is not None and live[num].group(2) == "blocked":
        return True, f"#{num} waits for the user already"
    if num is None and ITEM in live:
        num = ITEM
    if num is None:
        # --owner: the new item is claimed at once, so the worklog coordinator does not give it out as open work.
        ok, res = wl(["add", sudo_title(machine), "--desc", f"The self-heal loop (#{ITEM}, harness/selfheal.py) needs "
                      "one root command. The block text has it.", "--topic", "harness", "--owner", me(machine), *as_],
                     60.0)
        m = re.search(r"added #(\d+)", res)
        if not ok or not m:
            return False, f"wl add: {res}"
        num = int(m.group(1))
    ok, res = wl(["block", str(num), text, *as_], 60.0)
    return ok, res


def execute(acts: list[dict], machine: str, dry: bool, now: float, wl=None) -> list[str]:
    """Send the messages and the sudo request (not when dry); log each action. Returns one line per action."""
    from . import agentmail_bridge
    wl = wl or agentmail_bridge.http_wl
    out = []
    for a in acts:
        if a["do"] == "log":
            write_log(a["event"], now, **{k: v for k, v in a.items() if k not in ("do", "event")})
            out.append(f"{a['event']}: {a.get('summary') or a}")
            continue
        if dry:
            ok, res = True, "dry run"
        elif a["do"] == "block":
            ok, res = sudo_request(a["text"], machine, wl)
        else:
            ok, res = wl(["send", a["to"], a["text"], "--task", str(ITEM), "--as", sender(a["to"], machine)], 60.0)
        write_log(a["do"], now, dry=dry, ok=ok, result=str(res)[:200],
                  **{k: v for k, v in a.items() if k != "do"})
        out.append(f"{a['do']} {a.get('to', 'the user')}{' (dry run)' if dry else ''}: "
                   f"{'ok' if ok else 'FAILED ' + str(res)[:100]}")
    return out


def tick(st: dict, prev: dict, cur: dict, now: float, machine: str, dry: bool, wl=None) -> tuple[dict, list[str]]:
    r = gather(prev, cur, now, machine, wl)
    st, acts = step(st, now, r["reasons"], r["busy"], r["heavy_left"], r["culprits"], r["summary"], tuned(),
                    machine)
    return st, execute(acts, machine, dry, now, wl)


def containers_tick(seen: dict, machine: str, dry: bool, now: float, wl=None) -> list[str]:
    """Continue the containers that heavy left stopped, and report each container that hangs once (work item 2798)."""
    from . import heavy, heavy_gov
    out = []
    problems = heavy_gov.check_containers(seen, now)
    if not problems:
        return out
    links, rules, held = unit_links(machine, wl), load_rules(), heavy.holders()
    items = ItemOwners(machine, wl)
    for x in problems:
        who = next((str(h.get("who") or "") for h in held if x["unit"] and h.get("unit") == x["unit"]), "")
        owner = parent_worker(who) if "@" in who else owner_of({"key": x["name"]}, links, rules, machine, items)[0]
        act = {"do": "send", "to": owner, "text": x["text"]} if owner else \
            {"do": "escalate", "to": me(machine),
             "text": f"No known owner; you decide, do not send this to the user. On {machine}: {x['text']}"}
        lines = execute([{**act, "container": x["name"]}], machine, dry, now, wl)
        if any("FAILED" in line for line in lines):
            seen[x["cid"]]["told"] = False  # the next tick sends it again
        out += lines
    return out


async def run(stop, append_event=None) -> None:
    import asyncio
    if not sys.platform.startswith("linux") or mode() == "off":
        return
    machine = host()
    log.info("selfheal: every %.0f s; hold %.0f min; rate 1 per owner per cause per %.0f h (work item %d)",
             TICK_S, HOLD_S / 60, RATE_S / 3600, ITEM)
    prev, seen = pressure.sample(), {}
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), TICK_S)
        except asyncio.TimeoutError:
            pass
        if stop.is_set():
            break
        m = mode()
        if m == "off":
            continue
        try:
            cur = pressure.sample()
            st, lines = await asyncio.to_thread(tick, load(), prev, cur, time.time(), machine, m == "dry")
            prev = cur
            save(st)
            for line in lines:
                log.info("selfheal: %s", line)
        except Exception:
            log.exception("selfheal tick failed")
        try:
            for line in await asyncio.to_thread(containers_tick, seen, machine, m == "dry", time.time()):
                log.info("selfheal: container: %s", line)
        except Exception:
            log.exception("selfheal container check failed")


# ------------------------------------------------------------- status
def _hm(t) -> str:
    return time.strftime("%H:%M", time.localtime(float(t))) if t else "?"


def status_lines(st: dict | None = None, now: float | None = None) -> list[str]:
    st = load() if st is None else st
    now = time.time() if now is None else now
    m = mode()
    ep = st.get("episode")
    last = st.get("last") or {}
    age = f", last check {(now - float(last.get('ts') or now)) / 60:.0f} min ago" if last else ", no check yet"
    if not ep:
        le = st.get("last_episode") or {}
        tail = f"; last episode {_hm(le.get('since'))}-{_hm(le.get('end'))}" if le else ""
        return [f"self-heal loop (#{ITEM}, SELFHEAL_MODE {m}): calm{age}{tail}"]
    out = [f"self-heal loop (#{ITEM}, SELFHEAL_MODE {m}): OVER since {_hm(ep['since'])} "
           f"({(now - ep['since']) / 60:.0f} min){age}" + (f"; waits: {ep['waits']}" if ep.get("waits") else "")]
    for c in ep.get("culprits") or []:
        out.append(f"  culprit {c['key']} [{c.get('owner') or 'no owner'}]: {c['text']}")
    for key, t in sorted((ep.get("asked") or {}).items()):
        out.append(f"  asked {key.replace('|', ' about ')} at {_hm(t)}; next ask after {_hm(float(t) + RATE_S)}")
    if ep.get("escalated") is not None:
        out.append(f"  escalated to {ep.get('escalated_to') or 'the user'} at {_hm(ep['escalated'])}")
    elif ep.get("first_msg") is not None:
        out.append(f"  escalates at {_hm(ep['first_msg'] + ESCALATE_S)} if still over")
    return out


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        print("\n".join(status_lines()))
        return 0
    if cmd == "check":
        machine = host()
        prev = pressure.sample()
        time.sleep(10)
        cur = pressure.sample()
        now = time.time()
        r = gather(prev, cur, now, machine)
        print(f"now: {r['summary']}")
        print("over: " + ("; ".join(x["text"] for x in r["reasons"]) or "no"))
        print(f"the governor can still pause a heavy job: {r['heavy_left']}")
        for c in r["culprits"]:
            print(f"culprit [{c['kind']}] {c['key']}: {c['text']} -> {c.get('owner') or 'no owner'} ({c['how']})")
        # A dry tick as if the episode had held HOLD_S and each culprit was seen SEEN_MIN times; no state change.
        st = {"episode": {"since": now - HOLD_S, "seen": {c["key"]: SEEN_MIN for c in r["culprits"]},
                          "first_msg": None, "escalated": None, "asked": {}}, "sent": load().get("sent", {})}
        _, acts = step(st, now, r["reasons"], r["busy"], r["heavy_left"], r["culprits"], r["summary"], tuned(),
                       machine)
        for a in acts:
            if a["do"] in ("send", "escalate"):
                print(f"--- would {a['do']} to {a['to']} ({a.get('cause', 'decision')}):\n{a['text']}")
            elif a["do"] == "block":
                print(f"--- would ask the user (wl block): {a['text']}")
        if not any(a["do"] != "log" for a in acts):
            print("--- no action" + (" (the governor can still pause a heavy job)" if r["heavy_left"] else ""))
        return 0
    print(__doc__.split("CLI:")[1].strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
