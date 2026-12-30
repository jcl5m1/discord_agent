#!/usr/bin/env python3
"""make_report.py: make the HTML report of data/compute_bench.json (work item 2584).

    python3 scripts/bench/make_report.py data/compute_bench.json data/files/harness-2/reports/compute-benchmark.html

One self-contained HTML file: summary table, bar charts (inline SVG), notes per machine, and the
section "Use in the compute manager". Standard library only.
"""
import html
import json
import sys

RANK_TEXT = """
<h2 id="use">Use in the compute manager</h2>
<p>These are suggestions. The numbers are short tests on 2026-12-29 (arcade-rtx5070: 2026-12-30), with other jobs on most machines.
Use them as a relative scale, not as exact speeds.</p>
<h3>GPU jobs</h3>
<ol>
<li><b>28palomas-rtx3090</b> (RTX 3090, 24 GB): first choice for jobs whose data is on 28palomas. 75 fp16 TFLOPS,
the best device memory bandwidth (822 GB/s) and no transfer. It is busy with placeframe production: always use
<code>heavy</code> (classes gpu and gpu-short).</li>
<li><b>gx10-645d</b> (GB10): the fastest fp16/bf16 (85 TFLOPS) and the only node for jobs over 24 GB (unified
memory, 121 GiB). Use it for compute-bound jobs with small inputs. The link from 28palomas is slow (0.5 MB/s scp),
other users share the GPU and the CPU, and there is no GPU lock yet (work item 2431).</li>
<li><b>arcade-rtx5070</b> (RTX 5070, 12 GB): 69 fp16 TFLOPS, about 9 % less than the RTX 3090. It is the best remote node for
PyTorch jobs that fit 10 GB. It keeps 96 % of its speed in a 5 min run. Its network speed varies: the one sample
(0.4 MB/s from 28palomas, 3.6 MB/s from the internet) is not a steady value. Jobs with large inputs are OK if there is time
for the download. It is the user's Windows arcade PC.
Run each job through <code>noderun.py</code>: it stops the job when a game starts.</li>
<li><b>Google Colab T4</b>: 24 fp16 TFLOPS, 15 GB, startup about 20 s, about 1.3 CU/h. Good for burst jobs when
local GPUs are busy and the input is under 200 MB (heavy upload limit). Do not use bf16 on T4.
<b>Colab L4</b> had no capacity (HTTP 503, two times): do not count on it; a failed try costs about 3.5 min.</li>
<li><b>msi-gp66</b> (RTX 3080 Laptop, 8 GB): 41 fp16 TFLOPS. Use it when arcade-rtx5070 is not free and the job fits 8 GB. But it is the
user's Windows gaming laptop (no WSL), it can sleep, a game can take the GPU, and the link from 28palomas is about
0.1 MB/s. Use it for compute-bound jobs with very small inputs, and check <code>nvidia-smi</code> first.</li>
<li><b>msi-gt72s</b> (GTX 980, 8 GB, Maxwell): 3.6 fp32 TFLOPS, fp16 is slower (no tensor cores). It is on the home LAN
(70 MB/s scp), so it can take small fp32 or inference jobs with large inputs. It needs torch cu126 (sm_50 code).
The placeframe emulator runs there: do not use the GPU when an emulator runs.</li>
<li><b>acerhelios300</b> (GTX 1660 Ti, 6 GB): small fp32 jobs only (2.2 TFLOPS; fp16 is slow, no tensor cores).</li>
<li><b>MacBook Air M3</b> (MPS, 2.4 TFLOPS): not for GPU jobs. It is the user's laptop and the iOS build host.</li>
</ol>
<p>Not ranked: zbox (GTX 1050, 2 GB, 1.6 fp32 TFLOPS) is not for torch jobs:
see Video decode and encode.</p>
<h3>Video decode and encode</h3>
<ul>
<li><b>zbox</b> is a video decode/encode node: NVDEC decodes 1080p H.264 at about 390 fps and HEVC at about 470 fps
with about half a CPU core, and NVENC H.264 encodes at about 245 fps (p4), 2.6x x264 veryfast on its 4 cores. Use
<code>~/agent-work/bin/ffmpeg</code> there. The link is slow, so send it only small clips or video that is already there.</li>
<li><b>msi-gt72s</b>: NVDEC H.264 only (no HEVC on the GTX 980); NVENC H.264 about 215 fps. Its 8-thread CPU decodes
faster than NVDEC, but NVDEC leaves the CPU free.</li>
</ul>
<h3>CPU jobs</h3>
<ol>
<li><b>28palomas-rtx3090</b> for jobs with local data (116 GFLOPS while busy; use <code>heavy</code> ml-cpu).</li>
<li><b>msi-gt72s</b> (107 GFLOPS, 30 GB RAM, idle): the best CPU offload node. It is on the home LAN
(1 ms, 70 MB/s scp), so data transfer is cheap.</li>
<li><b>arcade-rtx5070</b> (185 GFLOPS, 6 cores, 32 GB RAM): the best multi-thread score after the MacBook. Large inputs are OK if there is time for the download.
<code>noderun.py</code> gives each job a below-normal priority, so that the user's programs go first.</li>
<li><b>zbox</b> (118 GFLOPS, 4 cores, 7 GB RAM): small CPU jobs with small inputs only (slow remote link).</li>
<li><b>gx10-645d</b> (151 GFLOPS while other users load it): CPU jobs that go with a GPU job there.</li>
<li><b>acerhelios300</b> (87 GFLOPS): harness machine, light jobs only.</li>
<li>Not for CPU jobs: Colab (1 core, 2 threads, 54 GFLOPS), MacBook Air M3 (fast matmul through Apple
Accelerate, but 8 GB RAM and the user's laptop).</li>
</ol>
<h3>Rules from this test</h3>
<ul>
<li>The link is often the limit: all remote nodes except msi-gt72s get 0.1 to 1.7 MB/s from 28palomas.
A job with 1 GB of input needs 10 to 30 min of transfer to them. Put the transfer time in the placement cost.</li>
<li>Count startup: local heavy jobs start at once when a slot is free; Colab T4 about 20 s; a GPU job on
28palomas can wait many minutes for GPU memory (this test waited about 20 min in gpu-short with --gpu-mem 5; with --gpu-mem 2 it started in 2 min).</li>
</ul>
"""


def g(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def fmt(v, nd=1):
    if v is None or isinstance(v, (dict, list)):
        return "-"
    return f"{v:,.{nd}f}" if isinstance(v, float) else html.escape(str(v))


def gpu_name(e):
    n = g(e, "gpu", "name")
    if n:
        return n
    smi = g(e, "sys", "nvidia_smi")
    if isinstance(smi, list) and smi:
        return smi[0]["name"] + " (not tested)"
    if isinstance(smi, dict):
        return "NVIDIA (driver error)"
    return "-"


def vram(e):
    v = g(e, "gpu", "vram_total_gib")
    if v:
        return v
    smi = g(e, "sys", "nvidia_smi")
    if isinstance(smi, list) and smi and smi[0].get("mem_total_mib"):
        return round(smi[0]["mem_total_mib"] / 1024, 1)
    return None


def bars(title, unit, rows, width=640):
    """Horizontal bar chart, one series. rows: [(label, value)]."""
    rows = [(k, v) for k, v in rows if isinstance(v, (int, float))]
    rows.sort(key=lambda r: -r[1])
    if not rows:
        return ""
    lw, rh, pad = 190, 26, 70
    h = rh * len(rows) + 10
    mx = max(v for _, v in rows) or 1
    pw = width - lw - pad
    out = [f'<figure><figcaption>{html.escape(title)}</figcaption>'
           f'<svg viewBox="0 0 {width} {h}" width="100%" role="img" aria-label="{html.escape(title)}">']
    for i, (k, v) in enumerate(rows):
        y = 5 + i * rh
        w = max(2, pw * v / mx)
        out.append(f'<g class="bar"><title>{html.escape(k)}: {fmt(v)} {unit}</title>'
                   f'<rect x="0" y="{y}" width="{width}" height="{rh}" fill="transparent"/>'
                   f'<text x="{lw - 8}" y="{y + 17}" text-anchor="end" class="lab">{html.escape(k)}</text>'
                   f'<rect x="{lw}" y="{y + 5}" width="{w:.1f}" height="{rh - 10}" rx="4" class="mark"/>'
                   f'<text x="{lw + w + 6:.1f}" y="{y + 17}" class="val">{fmt(v)}</text></g>')
    out.append(f'<line x1="{lw}" y1="0" x2="{lw}" y2="{h}" class="axis"/></svg></figure>')
    return "".join(out)


def main(src, dst):
    db = json.load(open(src))
    ms = db["machines"]
    tested = {k: e for k, e in ms.items() if "cpu" in e or "gpu" in e}
    other = {k: e for k, e in ms.items() if k not in tested}
    order = sorted(tested, key=lambda k: -(g(tested[k], "gpu", "fp16_tflops") or 0))
    head = ("Machine", "GPU", "VRAM GiB", "fp16 TFLOPS", "fp32 TFLOPS", "ResNet-50 img/s", "CPU multi GFLOPS",
            "CPU 1-thread GFLOPS", "RAM GiB", "Disk write MB/s", "Disk read MB/s", "Startup s", "Ping ms", "scp MB/s")
    rows = []
    for k in order:
        e = tested[k]
        rows.append((k, gpu_name(e), vram(e), g(e, "gpu", "fp16_tflops"), g(e, "gpu", "fp32_tflops"),
                     g(e, "gpu", "resnet50_fp16_b32_img_s"), g(e, "cpu", "fp64_gflops_mt"),
                     g(e, "cpu", "fp64_gflops_1t"), g(e, "sys", "ram_total_gib"), g(e, "disk", "write_mbs"),
                     g(e, "disk", "read_mbs"), e.get("startup_s", 0.0 if k == "28palomas-rtx3090" else None),
                     g(e, "net", "ping_ms_avg"), g(e, "net", "scp_mbs")))
    table = ["<table><thead><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr></thead><tbody>"]
    for r in rows:
        table.append("<tr>" + "".join(f"<td>{fmt(c) if i else '<b>' + html.escape(c) + '</b>'}</td>"
                                      for i, c in enumerate(r)) + "</tr>")
    for k, e in other.items():
        st = e.get("status", "-")
        table.append(f'<tr class="dim"><td><b>{html.escape(k)}</b></td><td colspan="{len(head) - 1}">'
                     f'{html.escape(st)}</td></tr>')
    table.append("</tbody></table>")

    charts = "".join([
        bars("GPU fp16 matmul, TFLOPS (higher is better)", "TFLOPS", [(r[0], r[3]) for r in rows]),
        bars("GPU fp32 matmul (no TF32), TFLOPS", "TFLOPS", [(r[0], r[4]) for r in rows]),
        bars("CPU fp64 matmul, all threads, GFLOPS", "GFLOPS", [(r[0], r[6]) for r in rows]),
        bars("Disk sequential write with fsync, MB/s", "MB/s", [(r[0], r[9]) for r in rows]),
        bars("scp throughput from 28palomas, MB/s", "MB/s", [(r[0], r[13]) for r in rows]),
    ])

    ck = [k for k in ("arcade-rtx5070", "28palomas-rtx3090", "msi-gp66", "colab-t4", "colab-l4") if k in ms]
    crows = (("GPU", gpu_name), ("VRAM GiB", vram), ("fp16 TFLOPS", lambda e: g(e, "gpu", "fp16_tflops")),
             ("fp32 TFLOPS", lambda e: g(e, "gpu", "fp32_tflops")),
             ("ResNet-50 img/s", lambda e: g(e, "gpu", "resnet50_fp16_b32_img_s")),
             ("Device copy GB/s", lambda e: g(e, "gpu", "dev_copy_gbs")),
             ("scp from 28palomas MB/s", lambda e: g(e, "net", "scp_mbs")))
    compare = ("<h2>arcade-rtx5070 against the other GPUs</h2><table><thead><tr><th></th>"
               + "".join(f"<th>{html.escape(k)}</th>" for k in ck) + "</tr></thead><tbody>"
               + "".join(f"<tr><td><b>{h}</b></td>" + "".join(f"<td>{fmt(fn(ms[k]))}</td>" for k in ck) + "</tr>"
                         for h, fn in crows) + "</tbody></table>"
               "<p>The PC is the best choice for PyTorch jobs that fit 10 GB and have small inputs, when the local RTX 3090 is "
               "busy. It is not the choice for large inputs from 28palomas: 1 GB takes about 45 min.</p>"
               "<p class=\"meta\">Colab L4 was not tested (no capacity). The RTX 3090 ran other jobs during its test, "
               "so its scores can be low. The laptop test used a smaller matmul (n=4096).</p>")

    fcols = (("H.264 NVDEC fps", "h264_nvdec_fps"), ("H.264 CPU dec fps", "h264_cpu_dec_fps"),
             ("HEVC NVDEC fps", "hevc_nvdec_fps"), ("HEVC CPU dec fps", "hevc_cpu_dec_fps"),
             ("NVENC H.264 p4 fps", "h264_nvenc_p4_fps"), ("NVENC H.264 p1 fps", "h264_nvenc_p1_fps"),
             ("NVENC HEVC p4 fps", "hevc_nvenc_p4_fps"), ("x264 veryfast fps", "x264_veryfast_cpu_fps"),
             ("x264 medium fps", "x264_medium_cpu_fps"))
    ffk = [k for k in order if isinstance(tested[k].get("ffmpeg"), dict)]
    fftable = ""
    if ffk:
        fftable = ["<table><thead><tr><th>Machine</th><th>GPU</th>" + "".join(f"<th>{h}</th>" for h, _ in fcols)
                   + "</tr></thead><tbody>"]
        for k in ffk:
            f = tested[k]["ffmpeg"]
            fftable.append(f"<tr><td><b>{html.escape(k)}</b></td><td>{html.escape(gpu_name(tested[k]))}</td>"
                           + "".join(f"<td>{fmt(f.get(c)) if f.get(c) is not None else 'n/a'}</td>" for _, c in fcols)
                           + "</tr>")
        fftable.append("</tbody></table>")
        f0 = tested[ffk[0]]["ffmpeg"]
        fftable = ("<h2>Video decode and encode (ffmpeg)</h2>" + "".join(fftable)
                   + f"<p class=\"meta\">{html.escape(f0.get('build', ''))}. Clip: {html.escape(f0.get('clip', ''))}. "
                   f"{html.escape(f0.get('method', ''))}. {html.escape(f0.get('encode_note', ''))} "
                   "CPU decode uses all cores; NVDEC uses about half a core. n/a: not supported by the GPU.</p>")

    notes = []
    for k in list(order) + list(other):
        e = ms[k]
        s = e.get("sys", {})
        bits = []
        if s:
            bits.append(f"{html.escape(s.get('cpu_model') or '?')}, {s.get('cpu_cores') or '?'} cores / "
                        f"{s.get('cpu_threads')} threads, {s.get('os')}, power: {s.get('power') or 'n/a'}, "
                        f"load {s.get('loadavg', '-')}, torch {s.get('torch') or g(e, 'gpu', 'torch') or '-'}")
        if e.get("role"):
            bits.append("Role: " + html.escape(e["role"]))
        for n in e.get("notes", []):
            bits.append(html.escape(n))
        for sub in ("net",):
            if g(e, sub, "scp_note"):
                bits.append("Network: " + html.escape(g(e, sub, "scp_note")))
        notes.append(f"<li><b>{html.escape(k)}</b><ul>" + "".join(f"<li>{b}</li>" for b in bits) + "</ul></li>")

    css = """
:root{--bg:#fff;--fg:#191919;--fg2:#666;--mark:#257de0;--line:#ddd;--alt:#f6f6f6}
@media (prefers-color-scheme:dark){:root{--bg:#191919;--fg:#efefef;--fg2:#9c9c9c;--mark:#338ced;--line:#333;--alt:#222}}
body{font:14px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--fg);max-width:1200px;margin:24px auto;padding:0 16px}
h1{font-size:22px}h2{margin-top:32px;font-size:18px}h3{font-size:15px}
table{border-collapse:collapse;width:100%;font-size:13px;display:block;overflow-x:auto}
th,td{border-bottom:1px solid var(--line);padding:4px 8px;text-align:right;white-space:nowrap}
th:first-child,td:first-child,td:nth-child(2){text-align:left}
tr:nth-child(even){background:var(--alt)} tr.dim td{color:var(--fg2)} tr.dim td:nth-child(2){text-align:left}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(480px,1fr));gap:12px 32px}
figure{margin:8px 0}figcaption{font-weight:600;margin-bottom:4px}
svg text{fill:var(--fg);font-size:12px} svg .val{fill:var(--fg2)} .mark{fill:var(--mark)}
.bar:hover .mark{opacity:.75} .axis{stroke:var(--line)}
code{background:var(--alt);padding:0 3px} .meta{color:var(--fg2)}
"""
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Compute benchmark of all reachable machines</title><style>{css}</style></head><body>
<h1>Compute benchmark of all reachable machines</h1>
<p class="meta">Work item {db.get('work_item', '')}. Test date: {html.escape(db.get('test_date', ''))}.
Data: <code>data/compute_bench.json</code> (updated {html.escape(db.get('updated', ''))}).
Script: <code>scripts/bench/compute_bench.py</code>. Go to <a href="#use">Use in the compute manager</a>.</p>
<h2>Summary</h2>
{''.join(table)}
<p class="meta">Startup: the time from the job request to the script start (Colab: runtime allocation and upload).
Local and SSH runs start at once when the machine has room. Ping and scp: from 28palomas over the tailnet (200 MB file).</p>
{compare}
<h2>Charts</h2><div class="charts">{charts}</div>
{fftable}
<h2>Test conditions</h2>
<ul>
<li>Most machines were shared or busy during the test: see the notes per machine. A busy GPU or CPU gives a lower score.</li>
<li>GPU: square matmul (n=8192, or 4096 when less than 10 GiB was free), 3 warmup runs, median of 10. TF32 is off.
Device copy and host-to-device copy (pinned 256 MiB). ResNet-50 inference with random weights, fp16, batch 32, channels-last.</li>
<li>CPU: numpy fp64 matmul n=2048 (best of 3 to 7) with 1 thread and with all threads. n=2048 is small: machines with many
cores get less than their peak. RAM: numpy copy of 256 MiB, counted as read + write.</li>
<li>Disk: 1 GB file in ~/bench-scratch, written in 4 MiB blocks with fsync, read back after posix_fadvise DONTNEED
(Linux). macOS reads can come from the page cache.</li>
<li>Temporary venvs (uv) were used where torch or numpy was missing, and deleted after the test.</li>
</ul>
<h2>Notes per machine</h2><ul>{''.join(notes)}</ul>
{RANK_TEXT}
<h2>Re-run for one machine</h2>
<p>See the README section "Compute benchmark". Then run
<code>python3 scripts/bench/make_report.py data/compute_bench.json data/files/harness-2/reports/compute-benchmark.html</code>.</p>
</body></html>
"""
    with open(dst, "w") as f:
        f.write(doc)
    print(f"wrote {dst}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
