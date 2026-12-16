"""heavy --class colab (#1573): run a GPU job on a Google Colab runtime, paid with the user's compute units (CU).

    heavy --class colab --gpu L4 [--colab-in PATH]... [--colab-out DIR] -- python train.py ...

The job runs like a local heavy job: one machine-wide slot (class colab, 1 unless HEAVY_SLOTS names it), the log
streams to heavy's stdout, the exit code is the job's. Steps (all with the `colab` CLI, google-colab-cli):

1. Policy: --gpu T4 (default) or L4. A100, H100 and G4 cost much more: they need --colab-allow-big AND
   HEAVY_COLAB_BIG_OK=1 (the user sets it after approving the job). TPUs are not offered.
2. Budget: HEAVY_COLAB_DAILY_CU (default 20) CU a day (local date; finished jobs of the day + running jobs). Over it the
   job waits (up to --max-wait, then exit 75) and the owner gets one Discord alert a day. A running job that takes the
   day over the limit is stopped (exit 75). Each job adds a line to data/heavy/colab-usage.jsonl: the CU estimate
   (the account's usage rate from `colab usage` x the wall time), the balance before and after, and "cu" (the larger).
3. Start: `colab new -s heavy-colab-<pid> --gpu G`. The session name is recorded in data/heavy/colab-sessions/ until
   the runtime is stopped.
4. Inputs: the --colab-in paths (default: the working folder; .git, .venv, node_modules, __pycache__ and the out
   folder are left out) are packed into one .tar.gz (at most HEAVY_COLAB_MAX_UPLOAD_MIB, default 200) and uploaded.
   On the runtime they are in /content/work, at their path relative to the working folder (others by their name).
5. Run: the command runs in /content/work with `bash -c` (one argument) or as an argv. $HEAVY_COLAB_OUT is
   /content/work/<out>.
6. Outputs: the job writes into --colab-out DIR (default colab-out, relative to the working folder). After the job (also
   when it fails) that folder is downloaded to DIR in the local working folder.
7. Stop: the runtime is ALWAYS stopped (`colab stop`): at the end, on failure, on SIGTERM/SIGINT/SIGHUP and on
   `heavy stop` (it sends SIGTERM to the colab job's heavy process). If heavy is killed hard, sweep() (heavy sweep, the
   uptime monitor every 5 min) stops each recorded runtime whose heavy process is gone.

Sign-in: the CLI keeps its OAuth token in the OS keyring. The harness is headless (the GNOME keyring is locked), so
heavy runs `colab` with PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring: the token is in
~/.local/share/python_keyring/keyring_pass.cfg (mode 600). The colab tool needs keyrings.alt:
`uv tool install --force --with keyrings.alt google-colab-cli`. The user signs in once: `heavy colab-login`.

Other machines: set HEAVY_COLAB_HOST=<host> (e.g. 28palomas-rtx3090). heavy then packs the inputs, sends them over ssh
to ~/heavy-colab-remote/<this host>-<pid>/ on that host, runs heavy --class colab there (one budget, one sign-in, one
slot for all machines), and fetches the out folder back. A stop of the local heavy closes the ssh session (-tt), and
the remote heavy then stops the runtime.

Relay (#1715): set HEAVY_COLAB_RELAY=<ssh host> (on 28palomas: the DO-VPS, root@64.227.93.174). The home network
(Xfinity Advanced Security) blocks the runtime hosts *.prod.r.colab.dev, so heavy then runs EVERY `colab` call as
`ssh <relay> colab ...` (the CLI's session list stays on the relay). The slot, the budget, the records and the sweep
stay on this machine. The packed inputs and the job script go to ~/heavy-colab-relay/<host>-<session>/ on the relay,
the outputs come back the same way, and that folder is removed after the job. The relay needs the colab tool
(HEAVY_COLAB_RELAY_BIN, default .local/bin/colab in its home) and the token file
~/.local/share/python_keyring/keyring_pass.cfg (mode 600).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from . import heavy

CLASS = "colab"
SMALL_GPUS = ("T4", "L4")
BIG_GPUS = ("A100", "H100", "G4")
# CU per hour if `colab usage` gives no rate (conservative: above the published rates).
RATE_GUESS = {"T4": 2.0, "L4": 2.5, "G4": 10.0, "A100": 15.0, "H100": 25.0}
KEYRING_ENV = {"PYTHON_KEYRING_BACKEND": "keyrings.alt.file.PlaintextKeyring"}
LOGIN_CMD = "PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring ~/.local/bin/colab usage"
WORK = "/content/work"
REMOTE_IN = "content/heavy-in.tgz"  # Jupyter contents paths are relative to /
REMOTE_OUT = "content/heavy-out.tgz"
EXCLUDE = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
BUDGET_POLL = 60.0
EX_TEMPFAIL = 75


class ColabError(RuntimeError):
    pass


class _Stopped(BaseException):
    """A signal arrived: unwind to the finally blocks (they stop the runtime)."""


# ------------------------------------------------------------- settings
def colab_bin() -> str:
    return (os.environ.get("HEAVY_COLAB_BIN") or shutil.which("colab")
            or str(Path.home() / ".local" / "bin" / "colab"))


def relay() -> str:
    """HEAVY_COLAB_RELAY: the ssh host that runs the colab CLI (#1715), or "" (run it here)."""
    return (os.environ.get("HEAVY_COLAB_RELAY") or "").strip()


def _argv(args: list[str], timeout: float | None = None, tty: bool = False) -> list[str]:
    """The command line of `colab ARGS`: local, or through ssh on the relay (with a remote timeout, so a cut ssh
    leaves no colab client behind; -tt for a long call: a closed ssh hangs up the remote client)."""
    host = relay()
    if not host:
        return [colab_bin(), *args]
    b = os.environ.get("HEAVY_COLAB_RELAY_BIN") or ".local/bin/colab"
    exe = shlex.quote(b) if b.startswith("/") else f'"$HOME"/{shlex.quote(b)}'
    line = f"env {' '.join(f'{k}={shlex.quote(v)}' for k, v in KEYRING_ENV.items())} {exe} {shlex.join(args)}"
    if timeout:
        line = f"timeout -k 10 {int(timeout)} {line}"
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30",
            *(["-tt"] if tty else []), host, line]


def _where() -> str:
    return relay() or socket.gethostname()


def daily_cu() -> float:
    try:
        return float(os.environ.get("HEAVY_COLAB_DAILY_CU", "20"))
    except ValueError:
        return 20.0


def max_upload() -> int:
    try:
        return int(float(os.environ.get("HEAVY_COLAB_MAX_UPLOAD_MIB", "200")) * 1048576)
    except ValueError:
        return 200 * 1048576


def usage_log() -> Path:
    return heavy.DIR / "colab-usage.jsonl"


def sessions_dir() -> Path:
    return heavy.DIR / "colab-sessions"


def today(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() if t is None else t))


# ------------------------------------------------------------- the colab CLI
def _env() -> dict:
    env = dict(os.environ)
    for k, v in KEYRING_ENV.items():
        env.setdefault(k, v)
    return env


def colab(args: list[str], timeout: float = 300) -> subprocess.CompletedProcess:
    """Run `colab ARGS` (no stdin: a sign-in prompt fails at once instead of hanging). Raises ColabError when the CLI
    asks for a sign-in."""
    try:
        r = subprocess.run(_argv(args, timeout), capture_output=True, text=True,
                           timeout=timeout + 30 if relay() else timeout, stdin=subprocess.DEVNULL, env=_env())
    except FileNotFoundError:
        raise ColabError(f"the colab CLI is not installed ({colab_bin()}): "
                         "uv tool install --with keyrings.alt google-colab-cli") from None
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"colab {' '.join(args[:1])} timed out after {timeout:g} s")
    if relay() and r.returncode == 127:
        raise ColabError(f"the colab CLI is not installed on the relay {relay()} (HEAVY_COLAB_RELAY): "
                         "uv tool install --with keyrings.alt google-colab-cli there")
    if "To authorize colab-cli" in (r.stdout + r.stderr):
        raise ColabError(f"Colab is not signed in on {_where()}. The user runs once: {LOGIN_CMD} "
                         "(open the URL with the Google account that has the Colab compute units, paste the code)")
    return r


_TOKEN_RE = re.compile(r"((?:proxy-token|token|access_token|authuser_token)=)[^&\s'\")]+", re.I)
_JWT_RE = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")


def cli_text(r: subprocess.CompletedProcess, tail: int = 600) -> str:
    """The end of a failed `colab` call's output for the log, with the runtime-proxy tokens (in the URLs it prints)
    removed. A TLS "wrong version number" from the runtime host (*.prod.r.colab.dev) means a network filter answers
    in its place (on 28palomas: a safebrowse.io redirect): the user must allow *.colab.dev on the network."""
    text = _JWT_RE.sub("<token>", _TOKEN_RE.sub(r"\1<token>", (r.stdout or "") + (r.stderr or ""))).strip()
    if "WRONG_VERSION_NUMBER" in text.upper() and "colab.dev" in text:
        text += ("\nheavy: the runtime host (*.prod.r.colab.dev) does not answer with TLS: a network filter "
                 "intercepts it. Allow *.colab.dev on the network (router or DNS filter), or set "
                 "HEAVY_COLAB_RELAY=<ssh host in a datacenter> (#1715), then run the job again.")
    return text[-tail:] if len(text) > tail else text


def account() -> dict | None:
    """{"balance": CU, "rate": CU/h} from `colab usage`, or None."""
    r = colab(["usage"], timeout=60)
    out = r.stdout + r.stderr
    bal = re.search(r"Current balance:\s*([-\d.]+)", out)
    rate = re.search(r"Usage rate:\s*([-\d.]+)", out)
    if r.returncode != 0 or not bal:
        return None
    return {"balance": float(bal.group(1)), "rate": float(rate.group(1)) if rate else None}


def sessions() -> list[dict]:
    """The runtimes of the account: [{"name": name or "?", "endpoint": ...}]."""
    r = colab(["sessions"], timeout=120)
    out = []
    for line in r.stdout.splitlines():
        m = re.match(r"\[([^\]]*)\]\s+(\S+)", line.strip())
        if m:
            out.append({"name": m.group(1), "endpoint": m.group(2)})
    return out


def stop_runtime(name: str, tries: int = 3) -> bool:
    """`colab stop -s NAME`; True when it is stopped or not there any more."""
    for i in range(tries):
        try:
            r = colab(["stop", "-s", name], timeout=180)
        except ColabError as e:
            print(f"heavy: colab stop {name}: {e}", file=sys.stderr, flush=True)
            return False
        text = r.stdout + r.stderr
        if r.returncode == 0 or "not found" in text.lower():
            return True
        print(f"heavy: colab stop {name} failed (try {i + 1}/{tries}): {cli_text(r, 300)}", file=sys.stderr,
              flush=True)
        time.sleep(min(30, 5 * (i + 1)))
    return False


# ------------------------------------------------------------- policy and budget
def gpu_policy(gpu: str, allow_big: bool) -> str | None:
    """None if the GPU may be used, else why not (for the error)."""
    g = (gpu or "").upper()
    if g in SMALL_GPUS:
        return None
    if g in BIG_GPUS:
        if allow_big and os.environ.get("HEAVY_COLAB_BIG_OK") == "1":
            return None
        return (f"--gpu {g} is refused. Colab policy (#1573): T4 and L4 run without asking; {', '.join(BIG_GPUS)} "
                f"cost about {RATE_GUESS[g]:g} CU/h (real money) and need the user's OK for this job: the job asks "
                "with --colab-allow-big, and the user's environment has HEAVY_COLAB_BIG_OK=1. Use the local GPU or "
                "T4/L4 if you can.")
    return f"--gpu {gpu!r} is not offered: use T4 or L4 ({', '.join(BIG_GPUS)} only with the user's OK)"


def _records() -> list[dict]:
    try:
        lines = usage_log().read_text().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines[-2000:]:
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def _running(skip: str | None = None) -> list[dict]:
    out = []
    d = sessions_dir()
    for p in sorted(d.glob("*.json")) if d.exists() else []:
        if p.stem == skip:
            continue
        try:
            out.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            pass
    return out


def used_today(skip: str | None = None, now: float | None = None) -> float:
    """CU of today's finished jobs plus the estimate of the running ones (except `skip`)."""
    day = today(now)
    done = sum(float(r.get("cu") or 0) for r in _records() if r.get("day") == day)
    live = sum(float(r.get("cu") or 0) for r in _running(skip) if r.get("day") == day)
    return done + live


def _alert_once(text: str) -> None:
    """One alert a day (the owner's Discord channel, as health alerts)."""
    mark = heavy.DIR / f"colab-alert-{today()}"
    if mark.exists():
        return
    try:
        heavy.DIR.mkdir(parents=True, exist_ok=True)
        mark.write_text(text)
    except OSError:
        return
    try:
        from . import health
        health.post_alert(text)
    except Exception as e:  # never let an alert stop the job's cleanup
        print(f"heavy: could not post the alert: {e}", file=sys.stderr, flush=True)


# ------------------------------------------------------------- inputs and outputs
def pack(paths: list[str], dest: Path, cwd: Path, out_dir: str) -> int:
    """Pack paths into dest (.tar.gz), each at its path relative to cwd (else its name). Returns the packed size."""
    cap = max_upload()
    raw = 0
    skip_out = (cwd / out_dir).resolve()

    def keep(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
        nonlocal raw
        if any(part in EXCLUDE for part in Path(ti.name).parts):
            return None
        if (cwd / ti.name).resolve() == skip_out:
            return None
        raw += ti.size
        if raw > 20 * cap:
            raise ColabError(f"the inputs are over {20 * cap // 1048576} MiB: name the inputs with --colab-in, or let "
                             "the job download big data itself")
        return ti

    with tarfile.open(dest, "w:gz") as t:
        for p in paths:
            src = (cwd / p).resolve()
            if not src.exists():
                raise ColabError(f"--colab-in {p}: no such file or folder")
            try:
                arc = str(src.relative_to(cwd.resolve())) or "."
            except ValueError:
                arc = src.name
            t.add(src, arcname=arc, filter=keep)
    size = dest.stat().st_size
    if size > cap:
        raise ColabError(f"the packed inputs are {size / 1048576:.0f} MiB, over HEAVY_COLAB_MAX_UPLOAD_MIB "
                         f"({cap // 1048576}): name the inputs with --colab-in, or let the job download big data")
    return size


def unpack(src: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(src, "r:gz") as t:
        if hasattr(tarfile, "data_filter"):
            t.extractall(dest, filter="data")
        else:  # pragma: no cover (Python < 3.12)
            t.extractall(dest)


def job_script(cmd: list[str], out_dir: str, env: dict) -> str:
    """The Python the runtime's kernel runs: unpack the inputs, run the command (log streamed), pack the outputs."""
    shell = cmd if len(cmd) > 1 else ["bash", "-c", cmd[0]]
    return f"""\
import os, subprocess, sys, tarfile
WORK = {WORK!r}
OUT = os.path.join(WORK, {out_dir!r})
os.makedirs(WORK, exist_ok=True)
if os.path.exists("/{REMOTE_IN}"):
    with tarfile.open("/{REMOTE_IN}") as t:
        t.extractall(WORK)
os.makedirs(OUT, exist_ok=True)
env = dict(os.environ, HEAVY_COLAB_OUT=OUT, **{env!r})
p = subprocess.Popen({shell!r}, cwd=WORK, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                     bufsize=1, errors="replace")
for line in p.stdout:
    print(line, end="", flush=True)
rc = p.wait()
with tarfile.open("/{REMOTE_OUT}", "w:gz") as t:
    t.add(OUT, arcname=".")
print(f"[heavy] job exit code {{rc}}", flush=True)
sys.exit(rc)
"""


# ------------------------------------------------------------- relay files
def _relay_dir(sess: str) -> str:
    return f"heavy-colab-relay/{socket.gethostname().split('.')[0]}-{sess}"


def _put(local: Path, rdir: str) -> str:
    """Copy a file to rdir on the relay; returns its path there (relative to the relay's home)."""
    dst = f"{rdir}/{local.name}"
    with local.open("rb") as f:
        r = _ssh(relay(), f"mkdir -p {shlex.quote(rdir)} && cat > {shlex.quote(dst)}", stdin=f, timeout=1800)
    if r.returncode != 0:
        raise ColabError(f"could not copy {local.name} to the relay {relay()} (ssh exit {r.returncode})")
    return dst


def _fetch(src: str, local: Path) -> bool:
    with local.open("wb") as f:
        r = _ssh(relay(), f"cat {shlex.quote(src)}", stdout=f, timeout=1800)
    return r.returncode == 0


# ------------------------------------------------------------- the job
def _record_session(name: str, rec: dict) -> None:
    sessions_dir().mkdir(parents=True, exist_ok=True)
    (sessions_dir() / f"{name}.json").write_text(json.dumps(rec))


def _log_usage(rec: dict) -> None:
    try:
        heavy.DIR.mkdir(parents=True, exist_ok=True)
        with usage_log().open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def _wait_turn(info: dict, max_wait: float) -> "heavy.Slot | None":
    """Wait for the daily budget and a colab slot. None after max_wait."""
    t0, said = time.time(), ""
    while True:
        used, limit = used_today(), daily_cu()
        if used >= limit:
            why = (f"the Colab daily budget is used: {used:.1f} of {limit:g} CU today (HEAVY_COLAB_DAILY_CU); "
                   "the job waits for the next day")
            _alert_once(f"heavy: Colab budget: {used:.1f} of {limit:g} CU used today on {socket.gethostname()}; "
                        f"a job of {info.get('who')} waits ({info.get('cmd', '')[:80]}). Raise HEAVY_COLAB_DAILY_CU "
                        "to let it run today.")
            poll = BUDGET_POLL
        else:
            slot = heavy.take_slot(CLASS, info)
            if slot is not None:
                heavy._say_wait(info, CLASS, None)
                return slot
            busy = ", ".join(f"{h.get('who')} ({h.get('name') or h.get('cmd', '')[:60]})"
                             for h in heavy.holders(CLASS)) or "?"
            why = f"all {heavy.slots().get(CLASS, 1)} {CLASS} slots are in use: {busy}"
            poll = heavy.POLL
        if why != said:
            print(f"heavy: waiting: {why}", file=sys.stderr, flush=True)
            said = why
        heavy._say_wait(info, CLASS, why)
        if time.time() - t0 > max_wait:
            heavy._say_wait(info, CLASS, None)
            return None
        time.sleep(poll)


def run(cmd: list[str], gpu: str = "T4", inputs: list[str] | None = None, out_dir: str = "colab-out",
        allow_big: bool = False, max_wait: float = 4 * 3600, name: str = "", prio: str | None = None) -> int:
    gpu = (gpu or "T4").upper()
    why = gpu_policy(gpu, allow_big)
    if why:
        print(f"heavy: {why}", file=sys.stderr)
        return 2
    out_dir = out_dir.strip("/") or "colab-out"
    if ".." in Path(out_dir).parts or Path(out_dir).is_absolute():
        print("heavy: --colab-out must be a folder inside the working folder", file=sys.stderr)
        return 2
    if not os.environ.get("HEAVY_COLAB_FORWARDED"):
        host = (os.environ.get("HEAVY_COLAB_HOST") or "").strip()
        if host and host not in (socket.gethostname(), socket.gethostname().split(".")[0], "localhost"):
            return forward(host, cmd, gpu, inputs or ["."], out_dir, allow_big, max_wait, name, prio)
    sweep()
    pid = os.getpid()
    sess = f"heavy-colab-{pid}"
    who = os.environ.get("WORKLOG_WORKER") or os.environ.get("USER", "?")
    cwd = Path.cwd()
    rerun = (["heavy", "--class", CLASS, "--gpu", gpu] + [x for p in (inputs or []) for x in ("--colab-in", p)]
             + (["--colab-out", out_dir] if out_dir != "colab-out" else []) + (["--name", name] if name else [])
             + (["--colab-allow-big"] if allow_big else []) + ["--", *cmd])
    info = {"pid": pid, "unit": sess, "who": who, "name": name, "cmd": " ".join(cmd)[:300], "mem": "-",
            "prio": heavy.prio_name(prio), "since": time.time(), "cwd": str(cwd), "rerun": shlex.join(rerun),
            "gpu": gpu, **({"from": os.environ["HEAVY_COLAB_FROM"]} if os.environ.get("HEAVY_COLAB_FROM") else {})}
    scratch = heavy.DIR / "colab-tmp" / sess
    rc, started, t_start, waited = 1, None, time.time(), 0.0
    before = after = None
    rate = RATE_GUESS[gpu]
    stopped_ok = True
    proc: subprocess.Popen | None = None
    budget_stop = created = False
    known: set | None = None
    rdir = ""  # the job's folder on the relay (HEAVY_COLAB_RELAY)

    def on_signal(signum, frame):
        raise _Stopped(signum)

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    slot = None
    try:
        w0 = time.time()
        slot = _wait_turn(info, max_wait)
        waited = time.time() - w0
        if slot is None:
            print(f"heavy: gave up after waiting {max_wait / 60:.0f} min", file=sys.stderr)
            return EX_TEMPFAIL
        before = account()
        if before is None:
            print("heavy: `colab usage` failed: is Colab reachable? Not started.", file=sys.stderr)
            return 1
        started = time.time()
        rec = {"name": sess, "pid": pid, "who": who, "gpu": gpu, "since": started, "day": today(started),
               "cmd": info["cmd"], "cwd": str(cwd), "rate": rate, "cu": 0.0}
        _record_session(sess, rec)  # before `colab new`: the reaper must know it even if heavy dies right after
        print(f"heavy: starting a Colab {gpu} runtime ({sess}); balance {before['balance']:.1f} CU", file=sys.stderr,
              flush=True)
        known = {s["endpoint"] for s in sessions()}
        r = colab(["new", "-s", sess, "--gpu", gpu], timeout=900)
        if r.returncode != 0:
            print(f"heavy: colab new failed: {cli_text(r)}", file=sys.stderr)
            return 1
        created = True
        now = account()
        if now and before.get("rate") is not None and now.get("rate") is not None and now["rate"] > before["rate"]:
            rate = now["rate"] - before["rate"]
        rec["rate"] = rate
        _record_session(sess, rec)
        scratch.mkdir(parents=True, exist_ok=True)
        tgz = scratch / "in.tgz"
        size = pack(inputs or ["."], tgz, cwd, out_dir)
        print(f"heavy: uploading the inputs ({size / 1048576:.1f} MiB)", file=sys.stderr, flush=True)
        if relay():
            rdir = _relay_dir(sess)
            print(f"heavy: Colab calls run on the relay {relay()} (HEAVY_COLAB_RELAY)", file=sys.stderr, flush=True)
        src = _put(tgz, rdir) if rdir else str(tgz)
        r = colab(["upload", "-s", sess, src, REMOTE_IN], timeout=1800)
        if r.returncode != 0:
            print(f"heavy: colab upload failed: {cli_text(r)}", file=sys.stderr)
            return 1
        script = scratch / "job.py"
        script.write_text(job_script(cmd, out_dir, {"HEAVY_UNIT": sess, "HEAVY_CLASS": CLASS}))
        spath = _put(script, rdir) if rdir else str(script)
        proc = subprocess.Popen(_argv(["exec", "-s", sess, "-f", spath, "--timeout", "0"], tty=bool(rdir)),
                                env=_env(), stdin=subprocess.DEVNULL, preexec_fn=_pdeathsig)
        while True:
            try:
                rc = proc.wait(timeout=heavy.POLL)
                break
            except subprocess.TimeoutExpired:
                rec["cu"] = round(rate * (time.time() - started) / 3600, 3)
                _record_session(sess, rec)
                used, limit = used_today(skip=sess) + rec["cu"], daily_cu()
                if used > limit:
                    budget_stop = True
                    msg = (f"heavy: Colab budget: {used:.1f} of {limit:g} CU used today: the job {sess} of {who} is "
                           f"stopped ({info['cmd'][:80]}). Raise HEAVY_COLAB_DAILY_CU and run it again.")
                    print(msg, file=sys.stderr, flush=True)
                    _alert_once(msg)
                    rc = EX_TEMPFAIL
                    break
        if not budget_stop:
            dst = f"{rdir}/out.tgz" if rdir else str(scratch / "out.tgz")
            r = colab(["download", "-s", sess, REMOTE_OUT, dst], timeout=1800)
            if r.returncode == 0 and rdir and not _fetch(dst, scratch / "out.tgz"):
                r = subprocess.CompletedProcess([], 1, "", f"could not copy the outputs from the relay {relay()}")
            if r.returncode == 0:
                unpack(scratch / "out.tgz", cwd / out_dir)
                print(f"heavy: outputs in {cwd / out_dir}", file=sys.stderr, flush=True)
            else:
                print(f"heavy: no outputs downloaded: {cli_text(r, 300)}", file=sys.stderr)
        return rc
    except _Stopped as e:
        print(f"heavy: signal {e.args[0]}: stopping the Colab runtime", file=sys.stderr, flush=True)
        rc = 128 + int(e.args[0])
        return rc
    except ColabError as e:
        print(f"heavy: {e}", file=sys.stderr)
        rc = 1
        return rc
    finally:
        for s in old:  # the cleanup must finish: a second signal does not cut it
            signal.signal(s, signal.SIG_IGN)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if started is not None:
            stopped_ok = stop_runtime(sess)
            if not created and known is not None:  # `colab new` failed or was cut: an assignment it made has no name
                try:
                    for s in sessions():
                        if s["name"] == "?" and s["endpoint"] not in known:
                            stopped_ok = stop_runtime(s["endpoint"]) and stopped_ok
                except ColabError:
                    pass
            if stopped_ok:
                (sessions_dir() / f"{sess}.json").unlink(missing_ok=True)
                print(f"heavy: Colab runtime {sess} stopped", file=sys.stderr, flush=True)
            else:
                msg = (f"heavy: could not stop the Colab runtime {sess} on {socket.gethostname()}: it spends CU. "
                       f"Run `colab stop -s {sess}` (the sweep tries again every 5 min).")
                print(msg, file=sys.stderr, flush=True)
                _alert_once(msg)
            try:
                after = account()
            except ColabError:
                after = None
            wall = time.time() - started
            est = rate * wall / 3600
            delta = (before["balance"] - after["balance"]) if (before and after) else None
            _log_usage({"ts": started, "end": time.time(), "day": today(started), "session": sess, "who": who,
                        "gpu": gpu, "cmd": info["cmd"], "cwd": str(cwd), "rc": rc, "wall_s": round(wall),
                        "rate": round(rate, 3), "cu_est": round(est, 3),
                        "balance_before": before and before["balance"], "balance_after": after and after["balance"],
                        "cu_balance_delta": None if delta is None else round(delta, 3),
                        "cu": round(max(est, delta or 0.0), 3), "stopped": stopped_ok,
                        **({"budget_stop": True} if budget_stop else {}),
                        **({"from": info["from"]} if info.get("from") else {})})
        stop_mark = heavy._take_stop_mark(pid)
        if stop_mark:
            print(f"heavy: stopped by `heavy stop` ({stop_mark.get('by')}"
                  + (f": {stop_mark['why']}" if stop_mark.get("why") else "") + ")", file=sys.stderr, flush=True)
        if slot is not None:
            slot.release()
        heavy._say_wait(info, CLASS, None)
        shutil.rmtree(scratch, ignore_errors=True)
        if rdir:
            try:
                _ssh(relay(), f"rm -rf {shlex.quote(rdir)}", timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                pass
        heavy._log({**info, "class": CLASS, "end": time.time(), "wall_s": round(time.time() - t_start - waited),
                    "waited_s": round(waited), "rc": rc, **({"stopped": stop_mark} if stop_mark else {})})
        for s, h in old.items():
            signal.signal(s, h)


def _pdeathsig():  # the local colab client gets SIGTERM if heavy dies
    try:
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
    except OSError:
        pass


# ------------------------------------------------------------- the reaper
def sweep() -> list[str]:
    """Stop the recorded Colab runtimes whose heavy process is gone (it was killed hard). Returns their names.
    Only runtimes heavy started (data/heavy/colab-sessions/), never other Colab sessions of the user."""
    out = []
    for rec in _running():
        sess = rec.get("name") or ""
        if not re.fullmatch(r"heavy-colab-\d+", sess) or heavy._owner_alive(sess):
            continue
        try:
            ok = stop_runtime(sess, tries=1)
        except ColabError:
            ok = False
        if not ok:
            continue
        (sessions_dir() / f"{sess}.json").unlink(missing_ok=True)
        since = float(rec.get("since") or time.time())
        rate = float(rec.get("rate") or RATE_GUESS.get(rec.get("gpu"), 2.0))
        cu = max(float(rec.get("cu") or 0), rate * (time.time() - since) / 3600)  # unknown end: count until now
        _log_usage({"ts": since, "end": time.time(), "day": rec.get("day") or today(since), "session": sess,
                    "who": rec.get("who"), "gpu": rec.get("gpu"), "cmd": rec.get("cmd"), "rc": None,
                    "wall_s": round(time.time() - since), "rate": rate, "cu_est": round(cu, 3), "cu": round(cu, 3),
                    "reaped": True, "stopped": True})
        out.append(f"colab:{sess}")
    return out


# ------------------------------------------------------------- other machines
def _ssh(host: str, remote_cmd: str, *, stdin=None, stdout=None, tty: bool = False, timeout: float | None = None,
         ) -> subprocess.CompletedProcess:
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", *(["-tt"] if tty else []), host, remote_cmd]
    return subprocess.run(args, stdin=stdin, stdout=stdout, timeout=timeout)


def forward(host: str, cmd: list[str], gpu: str, inputs: list[str], out_dir: str, allow_big: bool, max_wait: float,
            name: str, prio: str | None) -> int:
    """Run the job through heavy on HEAVY_COLAB_HOST (it holds the sign-in, the budget and the slot)."""
    me = socket.gethostname().split(".")[0]
    rdir = f"heavy-colab-remote/{me}-{os.getpid()}"
    remote_heavy = os.environ.get("HEAVY_COLAB_REMOTE_HEAVY", "github/jcl5m1/discord_agent/bin/heavy")
    cwd = Path.cwd()
    scratch = heavy.DIR / "colab-tmp" / f"fwd-{os.getpid()}"
    scratch.mkdir(parents=True, exist_ok=True)
    rc = 1

    def on_signal(signum, frame):
        raise _Stopped(signum)

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    proc = None
    try:
        tgz = scratch / "in.tgz"
        pack(inputs, tgz, cwd, out_dir)
        with tgz.open("rb") as f:
            r = _ssh(host, f"mkdir -p {shlex.quote(rdir)} && tar xzf - -C {shlex.quote(rdir)}", stdin=f, timeout=1800)
        if r.returncode != 0:
            print(f"heavy: could not send the inputs to {host} (ssh exit {r.returncode})", file=sys.stderr)
            return 1
        who = os.environ.get("WORKLOG_WORKER") or os.environ.get("USER", "?")
        args = (["--class", CLASS, "--gpu", gpu, "--colab-out", out_dir, "--max-wait", f"{max_wait:g}"]
                + (["--name", name] if name else []) + (["--prio", prio] if prio else [])
                + (["--colab-allow-big"] if allow_big else []) + ["--", *cmd])
        envs = {"HEAVY_COLAB_FORWARDED": "1", "HEAVY_COLAB_FROM": me, "WORKLOG_WORKER": f"{who}@{me}"}
        exe = shlex.quote(remote_heavy) if remote_heavy.startswith("/") else f'"$HOME"/{shlex.quote(remote_heavy)}'
        line = (f"cd {shlex.quote(rdir)} && env {' '.join(f'{k}={shlex.quote(v)}' for k, v in envs.items())} "
                f"{exe} {shlex.join(args)}")
        print(f"heavy: running the Colab job through {host}", file=sys.stderr, flush=True)
        # -tt: when this heavy stops, the remote heavy gets SIGHUP and stops the runtime.
        proc = subprocess.Popen(["ssh", "-o", "BatchMode=yes", "-tt", host, line], stdin=subprocess.DEVNULL)
        rc = proc.wait()
        with (scratch / "out.tgz").open("wb") as f:
            r = _ssh(host, f"cd {shlex.quote(rdir)} && test -d {shlex.quote(out_dir)} && "
                           f"tar czf - -C {shlex.quote(out_dir)} .", stdout=f, timeout=1800)
        if r.returncode == 0:
            unpack(scratch / "out.tgz", cwd / out_dir)
            print(f"heavy: outputs in {cwd / out_dir}", file=sys.stderr, flush=True)
        return rc
    except _Stopped as e:
        print(f"heavy: signal {e.args[0]}: stopping the job on {host}", file=sys.stderr, flush=True)
        rc = 128 + int(e.args[0])
        return rc
    except (ColabError, OSError, subprocess.TimeoutExpired) as e:
        print(f"heavy: {e}", file=sys.stderr)
        return 1
    finally:
        for s in old:
            signal.signal(s, signal.SIG_IGN)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
        try:
            _ssh(host, f"rm -rf {shlex.quote(rdir)}", timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            pass
        shutil.rmtree(scratch, ignore_errors=True)
        for s, h in old.items():
            signal.signal(s, h)


# ------------------------------------------------------------- status and sign-in
def status_lines() -> list[str]:
    lines = [f"colab budget: {used_today():.1f} of {daily_cu():g} CU used today (HEAVY_COLAB_DAILY_CU)"
             + (f"; colab CLI on the relay {relay()}" if relay() else "")]
    for r in _running():
        age = int((time.time() - float(r.get("since") or time.time())) / 60)
        lines.append(f"  colab runtime {r.get('name')} ({r.get('gpu')}, {r.get('who')}, {age} min, "
                     f"~{float(r.get('cu') or 0):.2f} CU): {str(r.get('cmd') or '')[:80]}")
    return lines


def login() -> int:
    """The user's one-time sign-in (interactive: it prints a URL and reads the code)."""
    print(f"Sign in on {_where()} with the Google account that has the Colab compute units. Same as: {LOGIN_CMD}",
          file=sys.stderr)
    try:
        return subprocess.call(_argv(["usage"], tty=bool(relay())), env=_env())
    except FileNotFoundError:
        print(f"heavy: the colab CLI is not installed ({colab_bin()})", file=sys.stderr)
        return 1
