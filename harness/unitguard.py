"""PreToolUse hook: agents must not freeze, stop or kill the harness itself (placeframe #1069).

Incident 2026-12-08: an agent paused a research build with
`systemctl --user freeze $(systemctl --user status <pid> | head -1 | awk '{print $2}')`. The build had been
started from an agent session, so its unit was discord-agent.service: the bot and every agent session froze
for 40 minutes.

The Claude provider adds this hook to every session (`--settings`, harness/providers/claude.py), for Bash
tool calls. It refuses (exit 2, the reason on stderr, which the agent reads):

- systemctl freeze / stop / kill / mask / disable --now / restart ... of a protected unit (the harness
  units given with --units, the slices that hold them, the user manager), also by glob or without the
  .service suffix; `systemctl --user exit`; and these verbs with a unit the hook can't read (`$(...)`,
  `$VAR`, backticks, from xargs). Restart is refused for the bot unit only: /restart and `wl update` are
  the paths for that. The other harness units may be restarted (that is how they are deployed).
- kill of the main process of a protected unit, kill -1 (all processes), kill of a pid from `$(systemctl ...)`.
- pkill whose pattern matches a protected main process (checked with pgrep), killall of its process name.
- writes to a protected unit's cgroup.freeze or cgroup.kill; loginctl kill-user / terminate-user.

The hook only reads: it never stops a command for other reasons, and any error in it allows the command
(it must never block all Bash calls). Standalone (standard library only), so it runs with `python -I`.

    python -I harness/unitguard.py --units discord-agent.service,discord-agent-watchdog.service,...
"""

from __future__ import annotations

import fnmatch
import json
import re
import shlex
import subprocess
import sys

# Verbs that stop a unit's processes. Restart is handled apart (bot unit only).
_STOP_VERBS = {"freeze", "stop", "kill", "mask", "clean", "isolate"}
_RESTART_VERBS = {"restart", "try-restart", "reload-or-restart", "try-reload-or-restart", "condrestart",
                  "force-reload"}
# systemctl options that take a value as the next word.
_VALUE_OPTS = {"-p", "--property", "-s", "--signal", "-H", "--host", "-M", "--machine", "-n", "--lines",
               "-o", "--output", "-t", "--type", "--state", "--job-mode", "--root", "--what", "--kill-whom",
               "--kill-value", "--timestamp", "--image", "--drop-in", "--when", "--message"}
# Units that hold the harness units: stopping or freezing them stops the harness too.
_PARENTS = ["app.slice", "user@*.service", "user-*.slice", "user.slice", "default.target",
            "graphical-session.target"]
_OPERATORS = {";", "&", "&&", "|", "||", "(", ")", "<", ">", ">>", "<<", "<<<", ">&", "<&", "|&", ";;"}
# Words that may come before the command word: `sudo systemctl ...`, `xargs -r kill`, `timeout 60 pkill ...`.
_PREFIXES = {"sudo", "env", "nohup", "timeout", "xargs", "nice", "ionice", "exec", "command", "then", "do",
             "else", "if", "while", "until", "!", "time", "setsid", "stdbuf", "chrt", "taskset", "{", "}"}

ALTERNATIVES = (
    "Stop only the job you started, never the harness unit: "
    "a `heavy` job (or big jobs for a demo): `heavy stop <job>|--class C|--all-nonprod` (`heavy status` lists them); "
    "a job in its own unit: `systemctl --user stop|freeze <that unit>`; "
    "another job: `kill -TERM|-STOP <job pid>` on its own process tree (`pstree -p <pid>`, `pkill -P <pid>`). "
    "A job that shows discord-agent.service as its unit runs in the harness's cgroup: never stop that unit. "
    "Start long jobs with `heavy` or `systemd-run --user --unit=<name> ...` so they get their own unit. "
    "To restart the harness, ask for /restart or use `wl update`."
)


def _norm(unit: str) -> str:
    unit = unit.strip("'\"")
    return unit if re.search(r"\.[a-z]+$", unit) else unit + ".service"


def _protected_match(unit: str, protected: list[str]) -> str | None:
    """The protected unit or parent this unit name (or glob) means, else None."""
    unit = _norm(unit)
    for p in protected + _PARENTS:
        if fnmatch.fnmatchcase(unit, p) or fnmatch.fnmatchcase(p, unit):
            return p
    return None


def commands(command: str) -> list[list[str]]:
    """The simple commands of a shell line, each from its command word on (prefixes like sudo, xargs,
    timeout 60, VAR=x dropped). Quoted text stays one word, so a commit message that names a unit is no
    command. `bash -c '...'` and `ssh host '...'` are read too. A `$(` leaves "$" as an argument."""
    try:
        lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        tokens = re.split(r"\s+|(?=[;|&()])|(?<=[;|&()])", command)
    out, cur = [], []
    for t in tokens + [";"]:
        if t in _OPERATORS:
            if cur:
                out.append(cur)
            cur = []
        elif t:
            cur.append(t)
    result = []
    for words in out:
        k = 0
        while k < len(words) and (words[k] in _PREFIXES or words[k].startswith("-") or words[k].isdigit()
                                  or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[k])):
            k += 1
        words = words[k:]
        if not words:
            continue
        result.append(words)
        name = words[0].rsplit("/", 1)[-1]
        if name in ("bash", "sh", "zsh", "dash") and "-c" in words[1:-1]:
            result += commands(words[words.index("-c") + 1])
        elif name == "ssh" and len(words) > 2:
            result += commands(words[-1])
    return result


def _check_systemctl(words: list[str], protected: list[str]) -> str | None:
    verb, units, now, k = None, [], False, 1
    while k < len(words):
        w = words[k]
        if w in _VALUE_OPTS:
            k += 2
            continue
        if w == "--now":
            now = True
        elif w.startswith("-"):
            pass
        elif verb is None:
            verb = w
        else:
            units.append(w)
        k += 1
    if verb is None:
        return None
    user = "--user" in words
    if verb == "exit" and user:
        return "`systemctl --user exit` stops the user manager and with it the harness."
    stopping = verb in _STOP_VERBS or (verb == "disable" and now)
    restarting = verb in _RESTART_VERBS
    if not (stopping or restarting):
        return None
    indirect = not units or any(c in u for u in units for c in ("$", "`"))
    if indirect and stopping:
        return (f"`systemctl {verb}` with a unit this check can't read (`$(...)`, a variable or xargs). "
                "Write the unit name itself, so it is clear it is not the harness unit.")
    for u in units:
        hit = _protected_match(u, protected)
        if not hit:
            continue
        if stopping:
            what = ("the harness itself (the bot and every agent session)" if hit in (protected[0], *_PARENTS)
                    else "a harness unit")
            return f"`systemctl {verb} {u}` would {verb} `{hit}`, {what}."
        if restarting and (hit == protected[0] or hit in _PARENTS):
            return (f"`systemctl {verb} {u}` would restart `{hit}`, the harness itself "
                    "(every agent session stops).")
    return None


def _main_pids(units: list[str]) -> dict[int, str]:
    try:
        out = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", *units],
                             capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return {}
    return {int(p): u for p, u in zip(out, units) if p.isdigit() and int(p) > 1}


def _comm(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip()
    except OSError:
        return ""


def _check_kill(words: list[str], pids: dict[int, str]) -> str | None:
    tool, args = words[0].rsplit("/", 1)[-1], words[1:]
    if tool == "kill":
        rest, k = [], 0
        while k < len(args):
            a = args[k]
            if a in ("-s", "-n", "--signal"):
                k += 2
                continue
            if a == "--":
                rest += args[k + 1:]
                break
            if a.startswith("-") and not re.fullmatch(r"-\d+", a):
                k += 1
                continue
            rest.append(a)
            k += 1
        # A bare "-<n>" is a signal when it comes first and more args follow (kill -9 123), else a pgid.
        if args and re.fullmatch(r"-\d+", args[0]) and len(args) > 1 and rest and rest[0] == args[0]:
            rest = rest[1:]
        for a in rest:
            if a == "-1":
                return "`kill -1` signals every process of this user, the harness too."
            n = a.lstrip("-")
            if n.isdigit() and int(n) in pids:
                return f"`kill {a}` would signal the main process of `{pids[int(n)]}`, the harness itself."
        return None
    if tool == "killall":
        names = [a for a in args if not a.startswith("-")]
        comms = {_comm(p): u for p, u in pids.items()}
        for n in names:
            if n in comms:
                return f"`killall {n}` would signal the main process of `{comms[n]}`, the harness itself."
        return None
    # pkill: ask pgrep which processes the same pattern selects.
    if any(c in a for a in args for c in ("$", "`")):
        return None
    pg, k = [], 0
    while k < len(args):
        a = args[k]
        if a == "--signal":
            k += 2
            continue
        if a.startswith("--signal=") or a in ("-e", "--echo") or re.fullmatch(r"-(\d+|[A-Z][A-Z0-9+-]*)", a):
            k += 1
            continue
        pg.append(a)
        k += 1
    try:
        out = subprocess.run(["pgrep", *pg], capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    for p in out:
        if p.isdigit() and int(p) in pids:
            return f"`pkill {' '.join(args)}` matches the main process of `{pids[int(p)]}`, the harness itself."
    return None


def check(command: str, protected: list[str], pids: dict[int, str] | None = None) -> str | None:
    """Why this shell command is refused, or None when it may run. pids: {main pid: unit}, read when needed."""
    if not protected:
        return None
    for unit in protected + ["app.slice"]:
        if re.search(re.escape(unit) + r"/cgroup\.(freeze|kill)", command) and re.search(r">|\btee\b", command):
            return f"Writing `{unit}`'s cgroup.freeze/cgroup.kill freezes or kills the harness."
    if re.search(r"\bloginctl\b.*\b(kill|terminate)-(user|session)\b", command):
        return "`loginctl kill/terminate-user` stops every process of this user, the harness too."
    cmds = commands(command)
    for words in cmds:
        if words[0].rsplit("/", 1)[-1] == "systemctl" and (why := _check_systemctl(words, protected)):
            return why
    killers = [w for w in cmds if w[0].rsplit("/", 1)[-1] in ("kill", "pkill", "killall")]
    if killers:
        if re.search(r"\bkill\b[^;|&\n]*\$\(\s*systemctl\b", command):
            return "`kill $(systemctl ...)` may signal the harness's main process (its MainPID)."
        if pids is None:
            pids = _main_pids(protected)
        for words in killers:
            if why := _check_kill(words, pids):
                return why
    return None


def main(argv: list[str]) -> int:
    try:
        units = []
        if "--units" in argv:
            units = [u for u in argv[argv.index("--units") + 1].split(",") if u]
        event = json.load(sys.stdin)
        if event.get("tool_name") != "Bash":
            return 0
        command = (event.get("tool_input") or {}).get("command") or ""
        why = check(command, units)
    except Exception:  # never block Bash because of a bug here
        return 0
    if not why:
        return 0
    sys.stderr.write(f"Refused by the harness guard (placeframe #1069): {why}\n{ALTERNATIVES}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
