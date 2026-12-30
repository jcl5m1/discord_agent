#!/usr/bin/env python3
"""compute_bench.py: a short, portable compute benchmark for one machine (work item 2584).

It prints one JSON line with the results. It needs the Python standard library. numpy gives the CPU and
memory scores; torch with CUDA gives the GPU scores; torchvision adds a ResNet-50 test.
The script works from a file or from stdin (`python - < compute_bench.py`), on Linux, macOS and Windows.

    python compute_bench.py                         all parts: sys,cpu,gpu,disk
    python compute_bench.py --parts sys,cpu         only some parts
    python compute_bench.py --disk-dir ~/bench-scratch   folder for the 1 GB disk test (deleted after)
    python compute_bench.py --gpu-seconds 90        time budget of the GPU part

The disk test writes the file with fsync and reads it back. On Linux it asks the kernel to drop the pages
of this file (posix_fadvise DONTNEED) before the read; on other systems the read can come from the page cache.

Tools that use the result (run on the harness machine, not on the node):
    python compute_bench.py net HOST [--scp-mb 200]           ping RTT and scp throughput from here to HOST
    python compute_bench.py merge data/compute_bench.json     merge JSON lines from stdin into the file
The report: scripts/bench/make_report.py.
"""
import argparse
import json
import os
import platform
import shutil
import socket
import statistics
import subprocess
import sys
import time

VERSION = 1


def run(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


# ---------------------------------------------------------------- system

def cpu_model():
    s = platform.system()
    if s == "Linux":
        try:
            for line in open("/proc/cpuinfo"):
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
        out = run(["lscpu"])
        for line in out.splitlines():
            if line.startswith("Model name"):
                return line.split(":", 1)[1].strip()
    if s == "Darwin":
        return run(["sysctl", "-n", "machdep.cpu.brand_string"])
    if s == "Windows":
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        except Exception:
            pass
    return platform.processor()


def physical_cores():
    try:
        import psutil
        return psutil.cpu_count(logical=False)
    except Exception:
        pass
    s = platform.system()
    if s == "Darwin":
        v = run(["sysctl", "-n", "hw.physicalcpu"])
        return int(v) if v.isdigit() else None
    if s == "Linux":
        out = run(["lscpu", "-p=Core,Socket"])
        cores = {l for l in out.splitlines() if l and not l.startswith("#")}
        return len(cores) or None
    return None


def memory_gib():
    """(total, available) in GiB."""
    s = platform.system()
    try:
        if s == "Linux":
            m = {}
            for line in open("/proc/meminfo"):
                k, v = line.split(":", 1)
                m[k] = int(v.split()[0]) * 1024
            return m["MemTotal"] / 2**30, m.get("MemAvailable", m["MemFree"]) / 2**30
        if s == "Darwin":
            total = int(run(["sysctl", "-n", "hw.memsize"]))
            page = int(run(["sysctl", "-n", "hw.pagesize"]) or 4096)
            free = 0
            for line in run(["vm_stat"]).splitlines():
                if any(w in line for w in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable")):
                    free += int(line.split(":")[1].strip().rstrip("."))
            return total / 2**30, free * page / 2**30
        if s == "Windows":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            return ms.ullTotalPhys / 2**30, ms.ullAvailPhys / 2**30
    except Exception:
        pass
    return None, None


def power_state():
    """'ac', 'battery' or None (a desktop, or unknown)."""
    s = platform.system()
    try:
        if s == "Windows":
            import ctypes

            class SPS(ctypes.Structure):
                _fields_ = [("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte),
                            ("BatteryLifePercent", ctypes.c_byte), ("SystemStatusFlag", ctypes.c_byte),
                            ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
            p = SPS()
            ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(p))
            if p.BatteryFlag & 128:          # no battery
                return None
            pct = p.BatteryLifePercent if p.BatteryLifePercent != -1 else None
            return {1: "ac", 0: "battery"}.get(p.ACLineStatus, "unknown") + (f" ({pct} % battery)" if pct is not None else "")
        if s == "Linux":
            base = "/sys/class/power_supply"
            if not os.path.isdir(base):
                return None
            bats = [d for d in os.listdir(base) if open(os.path.join(base, d, "type")).read().strip() == "Battery"]
            if not bats:
                return None
            for d in os.listdir(base):
                if open(os.path.join(base, d, "type")).read().strip() == "Mains":
                    return "ac" if open(os.path.join(base, d, "online")).read().strip() == "1" else "battery"
            return "unknown"
        if s == "Darwin":
            out = run(["pmset", "-g", "batt"])
            if "AC Power" in out:
                return "ac"
            if "Battery Power" in out:
                return "battery"
    except Exception:
        pass
    return None


def nvidia_smi():
    out = run(["nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu,driver_version",
               "--format=csv,noheader,nounits"])
    gpus = []
    for line in out.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) >= 5:
            num = lambda x: float(x) if x.replace(".", "", 1).isdigit() else None
            gpus.append({"name": f[0], "mem_total_mib": num(f[1]), "mem_used_mib": num(f[2]),
                         "util_pct": num(f[3]), "driver": f[4]})
    if not gpus and shutil.which("nvidia-smi"):
        err = subprocess.run(["nvidia-smi"], capture_output=True, text=True).stdout.strip().splitlines()
        return {"error": (err[0] if err else "nvidia-smi failed")[:200]}
    return gpus


def sys_info(disk_dir):
    total, avail = memory_gib()
    du = shutil.disk_usage(disk_dir if os.path.isdir(disk_dir) else os.path.expanduser("~"))
    info = {
        "hostname": socket.gethostname().split(".")[0].lower(),
        "os": f"{platform.system()} {platform.release()}",
        "os_version": platform.version()[:120],
        "arch": platform.machine(),
        "python": platform.python_version(),
        "cpu_model": cpu_model(),
        "cpu_cores": physical_cores(),
        "cpu_threads": os.cpu_count(),
        "ram_total_gib": round(total, 1) if total else None,
        "ram_avail_gib": round(avail, 1) if avail else None,
        "disk_free_gib": round(du.free / 2**30, 1),
        "power": power_state(),
        "nvidia_smi": nvidia_smi(),
    }
    if hasattr(os, "getloadavg"):
        info["loadavg"] = [round(x, 2) for x in os.getloadavg()]
    try:
        import numpy
        info["numpy"] = numpy.__version__
    except Exception:
        info["numpy"] = None
    try:
        import torch
        info["torch"] = torch.__version__
        info["torch_cuda"] = torch.version.cuda
        info["cuda_available"] = torch.cuda.is_available()
    except Exception:
        info["torch"] = None
    return info


# ---------------------------------------------------------------- CPU and memory

# Runs in a child process so that the BLAS thread count is set before numpy loads.
CPU_CHILD = r"""
import json, sys, time
import numpy as np
n = int(sys.argv[1])
a = np.random.rand(n, n); b = np.random.rand(n, n)
a @ b
ts = []
t_end = time.perf_counter() + 8
while len(ts) < 3 or (time.perf_counter() < t_end and len(ts) < 7):
    t = time.perf_counter(); a @ b; ts.append(time.perf_counter() - t)
print(json.dumps({"gflops": 2 * n**3 / min(ts) / 1e9, "runs": len(ts)}))
"""

THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
               "NUMEXPR_NUM_THREADS", "BLIS_NUM_THREADS")


def matmul_gflops(threads, n):
    env = dict(os.environ)
    for v in THREAD_VARS:
        if threads:
            env[v] = str(threads)
        else:
            env.pop(v, None)
    r = subprocess.run([sys.executable, "-c", CPU_CHILD, str(n)], capture_output=True, text=True, env=env, timeout=300)
    if r.returncode != 0:
        return {"error": r.stderr.strip()[-300:]}
    return json.loads(r.stdout.strip().splitlines()[-1])


def python_loop_s(n=5_000_000):
    best = None
    for _ in range(3):
        t = time.perf_counter()
        s = 0
        for i in range(n):
            s += i * i % 7
        dt = time.perf_counter() - t
        best = dt if best is None else min(best, dt)
    return best


def cpu_bench(mem_mb=256):
    res = {"python_loop_5M_s": round(python_loop_s(), 3)}
    try:
        import numpy as np
    except Exception:
        res["error"] = "numpy missing: no GFLOPS or memory test"
        return res
    n = 2048
    st = matmul_gflops(1, n)
    mt = matmul_gflops(0, n)
    res["matmul_n"] = n
    res["fp64_gflops_1t"] = round(st["gflops"], 1) if "gflops" in st else st
    res["fp64_gflops_mt"] = round(mt["gflops"], 1) if "gflops" in mt else mt
    # Memory bandwidth: numpy copy of mem_mb MiB, counted as read + write (as STREAM copy).
    nbytes = mem_mb * 2**20
    a = np.ones(nbytes // 8)
    b = np.empty_like(a)
    np.copyto(b, a)
    ts = []
    for _ in range(8):
        t = time.perf_counter()
        np.copyto(b, a)
        ts.append(time.perf_counter() - t)
    res["mem_copy_gbs"] = round(2 * nbytes / min(ts) / 1e9, 1)
    return res


# ---------------------------------------------------------------- GPU

def gpu_bench(budget_s):
    try:
        import torch
    except Exception:
        return {"skipped": "torch missing"}
    if not torch.cuda.is_available():
        mps = getattr(torch.backends, "mps", None)
        if mps and mps.is_available():
            return mps_bench(torch, budget_s)
        return {"skipped": "no CUDA or MPS"}
    t_start = time.time()
    dev = torch.device("cuda")
    p = torch.cuda.get_device_properties(0)
    free, total = torch.cuda.mem_get_info()
    res = {"name": p.name, "cc": f"{p.major}.{p.minor}", "sm_count": p.multi_processor_count,
           "vram_total_gib": round(total / 2**30, 1), "vram_free_gib": round(free / 2**30, 1),
           "torch": torch.__version__, "cuda": torch.version.cuda}
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False

    def timed(fn, iters=10, warm=3):
        for _ in range(warm):
            fn()
        torch.cuda.synchronize()
        ts = []
        for _ in range(iters):
            s, e = torch.cuda.Event(enable_timing=True), torch.cuda.Event(enable_timing=True)
            s.record()
            fn()
            e.record()
            e.synchronize()
            ts.append(s.elapsed_time(e) / 1000)
            if time.time() - t_start > budget_s:
                break
        return statistics.median(ts)

    small = free < 10 * 2**30
    n = 4096 if small else 8192
    res["matmul_n"] = n
    for name, dt in (("fp32", torch.float32), ("fp16", torch.float16), ("bf16", torch.bfloat16)):
        if time.time() - t_start > budget_s:
            res[f"{name}_tflops"] = None
            continue
        try:
            a = torch.randn(n, n, device=dev, dtype=dt)
            b = torch.randn(n, n, device=dev, dtype=dt)
            t = timed(lambda: a @ b)
            res[f"{name}_tflops"] = round(2 * n**3 / t / 1e12, 2)
            del a, b
        except Exception as e:
            res[f"{name}_tflops"] = None
            res[f"{name}_error"] = str(e)[:200]
        torch.cuda.empty_cache()
    # Device memory bandwidth: copy (read + write).
    nb = (256 if small else 1024) * 2**20
    x = torch.empty(nb, dtype=torch.uint8, device=dev)
    y = torch.empty_like(x)
    t = timed(lambda: y.copy_(x), iters=20)
    res["dev_copy_gbs"] = round(2 * nb / t / 1e9, 1)
    del x, y
    # Host to device, pinned 256 MiB.
    hb = 256 * 2**20
    h = torch.empty(hb, dtype=torch.uint8).pin_memory()
    d = torch.empty(hb, dtype=torch.uint8, device=dev)
    t = timed(lambda: d.copy_(h, non_blocking=True), iters=10)
    res["h2d_gbs"] = round(hb / t / 1e9, 1)
    del h, d
    torch.cuda.empty_cache()
    # ResNet-50 inference, fp16, batch 32 (random weights, no download).
    try:
        import torchvision
        if time.time() - t_start < budget_s - 20:
            m = torchvision.models.resnet50(weights=None).to(dev).half().eval().to(memory_format=torch.channels_last)
            inp = torch.randn(32, 3, 224, 224, device=dev, dtype=torch.float16).to(memory_format=torch.channels_last)
            with torch.inference_mode():
                t = timed(lambda: m(inp), iters=20, warm=5)
            res["resnet50_fp16_b32_img_s"] = round(32 / t, 1)
            del m, inp
        else:
            res["resnet50_fp16_b32_img_s"] = None
    except ImportError:
        res["resnet50_fp16_b32_img_s"] = None
        res["resnet50_note"] = "torchvision missing"
    except Exception as e:
        res["resnet50_fp16_b32_img_s"] = None
        res["resnet50_note"] = str(e)[:200]
    torch.cuda.empty_cache()
    res["peak_alloc_gib"] = round(torch.cuda.max_memory_allocated() / 2**30, 2)
    res["seconds"] = round(time.time() - t_start, 1)
    return res


def mps_bench(torch, budget_s, n=2048):
    """Apple GPU (Metal, MPS). Small sizes: the memory is shared with the system."""
    t_start = time.time()
    dev = torch.device("mps")
    res = {"name": "Apple GPU (MPS)", "backend": "mps", "torch": torch.__version__, "matmul_n": n}

    def timed(fn, iters=10, warm=3):
        for _ in range(warm):
            fn()
        torch.mps.synchronize()
        ts = []
        for _ in range(iters):
            t = time.perf_counter()
            fn()
            torch.mps.synchronize()
            ts.append(time.perf_counter() - t)
            if time.time() - t_start > budget_s:
                break
        return statistics.median(ts)

    for name, dt in (("fp32", torch.float32), ("fp16", torch.float16), ("bf16", torch.bfloat16)):
        try:
            a = torch.randn(n, n, device=dev, dtype=dt)
            b = torch.randn(n, n, device=dev, dtype=dt)
            res[f"{name}_tflops"] = round(2 * n**3 / timed(lambda: a @ b) / 1e12, 2)
            del a, b
        except Exception as e:
            res[f"{name}_tflops"] = None
            res[f"{name}_error"] = str(e)[:200]
    nb = 128 * 2**20
    x = torch.empty(nb, dtype=torch.uint8, device=dev)
    y = torch.empty_like(x)
    res["dev_copy_gbs"] = round(2 * nb / timed(lambda: y.copy_(x), iters=20) / 1e9, 1)
    h = torch.empty(nb, dtype=torch.uint8)
    res["h2d_gbs"] = round(nb / timed(lambda: x.copy_(h)) / 1e9, 1)
    del x, y, h
    torch.mps.empty_cache()
    res["seconds"] = round(time.time() - t_start, 1)
    return res


# ---------------------------------------------------------------- disk

def disk_bench(folder, mb=1024):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"bench-{os.getpid()}.bin")
    chunk = os.urandom(4 * 2**20)
    res = {"dir": folder, "size_mb": mb}
    try:
        t = time.perf_counter()
        with open(path, "wb", buffering=0) as f:
            for _ in range(mb // 4):
                f.write(chunk)
            os.fsync(f.fileno())
        res["write_mbs"] = round(mb / (time.perf_counter() - t), 1)
        cache = "page cache possible"
        if hasattr(os, "posix_fadvise"):
            fd = os.open(path, os.O_RDONLY)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            os.close(fd)
            cache = "file pages dropped (fadvise)"
        t = time.perf_counter()
        with open(path, "rb", buffering=0) as f:
            while f.read(4 * 2**20):
                pass
        res["read_mbs"] = round(mb / (time.perf_counter() - t), 1)
        res["read_cache"] = cache
    finally:
        try:
            os.remove(path)
            os.rmdir(folder)
        except OSError:
            pass
    return res


# ---------------------------------------------------------------- net and merge (harness side)

def net_test(host, scp_mb):
    res = {"from": socket.gethostname().split(".")[0].lower(), "to": host}
    addr = host  # an ssh alias: ping its HostName
    for line in run(["ssh", "-G", host]).splitlines():
        if line.startswith("hostname "):
            addr = line.split()[1]
    if platform.system() == "Windows":
        out = run(["ping", "-n", "10", addr], timeout=60)
    else:
        out = run(["ping", "-c", "10", "-i", "0.3", addr], timeout=60)
    for line in out.splitlines():
        if "min/avg" in line or "rtt" in line:
            v = line.split("=")[1].split()[0].split("/")
            res["ping_ms_min"], res["ping_ms_avg"] = float(v[0]), float(v[1])
    if scp_mb:
        src = os.path.expanduser(f"~/bench-scratch/scp-{os.getpid()}.bin")
        os.makedirs(os.path.dirname(src), exist_ok=True)
        try:
            with open(src, "wb") as f:
                blk = os.urandom(2**20)
                for _ in range(scp_mb):
                    f.write(blk)
            t = time.perf_counter()
            r = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", src, f"{host}:bench-scp.bin"],
                               capture_output=True, text=True, timeout=600)
            dt = time.perf_counter() - t
            if r.returncode == 0:
                res["scp_mbs"] = round(scp_mb / dt, 1)
            else:
                res["scp_error"] = r.stderr.strip()[-200:]
            subprocess.run(["ssh", "-o", "BatchMode=yes", host, "rm bench-scp.bin"],
                           capture_output=True, timeout=60)
        finally:
            os.remove(src)
            try:
                os.rmdir(os.path.dirname(src))
            except OSError:
                pass
    return res


def merge(path):
    """Merge result lines from stdin into path (a JSON object with one entry per machine)."""
    try:
        db = json.load(open(path))
    except (OSError, ValueError):
        db = {"version": VERSION, "machines": {}}
    for line in sys.stdin:
        line = line.strip()
        if not line.startswith("{"):
            continue
        r = json.loads(line)
        key = r.get("machine") or r.get("sys", {}).get("hostname") or r.get("to")
        cur = db["machines"].setdefault(key, {})
        for k, v in r.items():
            if isinstance(v, dict) and isinstance(cur.get(k), dict):
                cur[k].update(v)
            else:
                cur[k] = v
    db["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(db, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    print(f"merged into {path}: {', '.join(sorted(db['machines']))}")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "net":
        ap = argparse.ArgumentParser(prog="compute_bench.py net")
        ap.add_argument("host")
        ap.add_argument("--scp-mb", type=int, default=200)
        ap.add_argument("--machine", help="key in the JSON file (default: HOST)")
        a = ap.parse_args(sys.argv[2:])
        print(json.dumps({"machine": a.machine or a.host, "net": net_test(a.host, a.scp_mb)}))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "merge":
        merge(sys.argv[2])
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--parts", default="sys,cpu,gpu,disk")
    ap.add_argument("--disk-dir", default=os.path.join(os.path.expanduser("~"), "bench-scratch"))
    ap.add_argument("--disk-mb", type=int, default=1024)
    ap.add_argument("--mem-mb", type=int, default=256, help="size of the RAM copy test (small machines: 128)")
    ap.add_argument("--gpu-seconds", type=float, default=100)
    ap.add_argument("--machine", help="key in the JSON file (default: the hostname)")
    ap.add_argument("--note", help="free text, e.g. 'GPU shared with placeframe jobs'")
    ap.add_argument("--t0", type=float, help="epoch seconds when the caller asked for the job: gives startup_s "
                    "(queue + setup until this script runs, e.g. a Colab runtime)")
    a = ap.parse_args()
    t_run = time.time()
    parts = set(a.parts.split(","))
    out = {"bench_version": VERSION, "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    s = sys_info(a.disk_dir)
    out["machine"] = a.machine or s["hostname"]
    if a.t0:
        out["startup_s"] = round(t_run - a.t0, 1)
    if "sys" in parts:
        out["sys"] = s
    if "cpu" in parts:
        out["cpu"] = cpu_bench(a.mem_mb)
    if "gpu" in parts:
        try:
            out["gpu"] = gpu_bench(a.gpu_seconds)
        except Exception as e:
            out["gpu"] = {"error": f"{type(e).__name__}: {e}"[:300]}
    if "disk" in parts:
        try:
            out["disk"] = disk_bench(a.disk_dir, a.disk_mb)
        except Exception as e:
            out["disk"] = {"error": f"{type(e).__name__}: {e}"[:300]}
    if a.note:
        out.setdefault("notes", []).append(a.note)
    print(json.dumps(out))


if __name__ == "__main__":
    main()
