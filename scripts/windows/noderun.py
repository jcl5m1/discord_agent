"""noderun.py: run an agent job on the user's Windows game PC, and stop it when a game starts (work item 2769).

    python noderun.py check                 exit 0 if the PC is free, 75 (and the reason) if not
    python noderun.py run -- CMD [ARGS...]  check, then run CMD with below-normal priority

"Not free" means one of these:
- Steam runs a game: RunningAppID in HKCU\\Software\\Valve\\Steam is not 0.
- A process that is not part of the job uses 25 % or more of a GPU engine in 2 checks in a row.
`run` checks every 5 s. If the PC is not free, it stops the job and all its child processes at once and exits
with 76. Otherwise the exit code is the exit code of the job. The job stops also when noderun itself is stopped.
It does not see a user who only reads or types: that uses almost no GPU.

It uses the Python standard library only and changes no system setting. The copy on arcade-rtx5070 is
C:\\Users\\ArcadeProfile\\agent-work\\bin\\noderun.py.
For a test: NODERUN_FAKE_FILE names a file. While it exists, its text is a fake value: "appid 123" or "gpu 60".
"""
import ctypes
import os
import subprocess
import sys
import time

INTERVAL_S = 5
GPU_PCT = 25.0
GPU_HITS = 2
EXIT_BUSY, EXIT_STOPPED = 75, 76
BELOW_NORMAL = 0x4000


def pid_use(samples):
    """{pid: highest use of one engine in %} from (instance name, value) of the counter "GPU Engine"."""
    engines = {}
    for name, value in samples:
        part = name.split("_")  # pid_1234_luid_0x0_0x1_phys_0_eng_0_engtype_3D
        if len(part) > 1 and part[0] == "pid" and part[1].isdigit():
            key = (int(part[1]), name)
            engines[key] = engines.get(key, 0.0) + value
    use = {}
    for (pid, _), value in engines.items():
        use[pid] = max(use.get(pid, 0.0), value)
    return use


class Guard:
    """Decides if the PC is free. steam(), gpu() and own() read the PC; tests replace them."""

    def __init__(self, steam, gpu, own):
        self.steam, self.gpu, self.own, self.hits = steam, gpu, own, 0

    def reason(self):
        """Why the PC is not free now, or None."""
        appid = self.steam()
        if appid:
            return f"Steam runs a game (RunningAppID {appid})"
        use = self.gpu()
        own = self.own()  # after gpu(): a new child process of the job is in the list
        pid, pct = max(((p, v) for p, v in use.items() if p not in own), key=lambda x: x[1], default=(0, 0.0))
        self.hits = self.hits + 1 if pct >= GPU_PCT else 0
        return f"process {pid} uses {pct:.0f} % of the GPU" if self.hits >= GPU_HITS else None


# ---------------------------------------------------------------- Windows

def fake():
    try:
        with open(os.environ["NODERUN_FAKE_FILE"]) as f:
            kind, value = f.read().split()
        return kind, float(value)
    except (KeyError, OSError, ValueError):
        return None, 0.0


def steam_appid():
    import winreg
    kind, value = fake()
    if kind == "appid":
        return int(value)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            return int(winreg.QueryValueEx(k, "RunningAppID")[0])
    except FileNotFoundError:  # no Steam
        return 0


class GpuCounter:
    """The GPU use of each process, from the Windows performance counters."""

    class Item(ctypes.Structure):
        _fields_ = [("name", ctypes.c_wchar_p), ("status", ctypes.c_ulong), ("value", ctypes.c_double)]

    def __init__(self):
        self.pdh = ctypes.WinDLL("pdh")
        self.query, self.counter = ctypes.c_void_p(), ctypes.c_void_p()
        self._ok(self.pdh.PdhOpenQueryW(None, None, ctypes.byref(self.query)))
        self._ok(self.pdh.PdhAddEnglishCounterW(self.query, r"\GPU Engine(*)\Utilization Percentage", None,
                                                ctypes.byref(self.counter)))
        self._ok(self.pdh.PdhCollectQueryData(self.query))

    @staticmethod
    def _ok(status):
        if status:
            raise OSError(f"GPU counter error 0x{status & 0xffffffff:08x}")

    def __call__(self):
        kind, value = fake()
        if kind == "gpu":
            return {0: value}
        self._ok(self.pdh.PdhCollectQueryData(self.query))
        size, count = ctypes.c_ulong(0), ctypes.c_ulong(0)
        args = (self.counter, 0x200, ctypes.byref(size), ctypes.byref(count))  # PDH_FMT_DOUBLE
        self.pdh.PdhGetFormattedCounterArrayW(*args, None)
        buf = ctypes.create_string_buffer(size.value)
        self._ok(self.pdh.PdhGetFormattedCounterArrayW(*args, buf))
        items = ctypes.cast(buf, ctypes.POINTER(self.Item))
        return pid_use([(items[i].name, items[i].value) for i in range(count.value) if items[i].status in (0, 1)])


class Job:
    """A Windows job object that holds noderun and, by inheritance, each process that the job starts."""

    def __init__(self):
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.CreateJobObjectW.restype = self.k.GetCurrentProcess.restype = ctypes.c_void_p
        me = ctypes.c_void_p(self.k.GetCurrentProcess())
        self.h = ctypes.c_void_p(self.k.CreateJobObjectW(None, None))
        limits = (ctypes.c_uint64 * 18)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, 144 bytes
        limits[2] = 0x2000  # LimitFlags: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not (self.k.SetInformationJobObject(self.h, 9, ctypes.byref(limits), 144)
                and self.k.AssignProcessToJobObject(self.h, me) and self.k.SetPriorityClass(me, BELOW_NORMAL)):
            raise ctypes.WinError(ctypes.get_last_error())

    def pids(self):
        ids = (ctypes.c_uint64 * 1025)()  # two DWORD counts, then the process IDs
        if not self.k.QueryInformationJobObject(self.h, 3, ctypes.byref(ids), ctypes.sizeof(ids), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return set(ids[1:1 + (ids[0] >> 32)])

    def stop(self, code):
        """Stop every process of the job, noderun too. noderun exits with this code."""
        self.k.TerminateJobObject(self.h, code)


def say(text):
    try:
        print(f"noderun: {text}", file=sys.stderr, flush=True)
    except OSError:  # the ssh connection is gone; the guard must continue
        pass


def main(argv):
    if argv[:1] == ["check"] and len(argv) == 1:
        job = None
    elif argv[:2] == ["run", "--"] and len(argv) > 2:
        job = Job()
    else:
        print(__doc__)
        return 2
    guard = Guard(steam_appid, GpuCounter(), job.pids if job else lambda: {os.getpid()})
    for _ in range(GPU_HITS):
        time.sleep(1)
        why = guard.reason()
        if why:
            say(f"the PC is not free: {why}")
            return EXIT_BUSY
    if not job:
        print("free")
        return 0
    child = subprocess.Popen(argv[2:])
    while True:
        try:
            return child.wait(timeout=INTERVAL_S)
        except subprocess.TimeoutExpired:
            pass
        try:
            why = guard.reason()
        except Exception as e:  # a guard that can not see must not let the job run
            why = f"the check failed: {e}"
        if why:
            say(f"job stopped: {why}")
            job.stop(EXIT_STOPPED)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
