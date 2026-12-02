#!/usr/bin/env python3
"""AIQE.device.devmon — Android / Linux 进程资源采样与泄漏趋势判定（仅标准库）。

用途：长稳 / 压力测试期间，对指定进程周期采样 CPU、RSS、Swap、线程数、FD 数
（Android 可选 PSS），输出 CSV，并用线性趋势 + 首尾分位对比判断是否疑似泄漏。

  # 列出目标设备上内存占用最高的进程，挑选被测对象
  python3 -m AIQE.device.devmon list --adb [--serial SERIAL]

  # 采样：按进程名（进程重启会自动跟踪新 PID 并记录事件）
  python3 -m AIQE.device.devmon sample --adb --name audioserver --name android.hardware.audio.service \
      --interval 5 --duration 3600 --out runs/audio-1h

  # 本机 Linux（或在设备 shell 里直接跑）
  python3 -m AIQE.device.devmon sample --local --pid 1234 --interval 1 --duration 60 --out runs/demo

  # 离线分析（采样结束会自动分析；也可对已有 CSV 重跑、调阈值）
  python3 -m AIQE.device.devmon analyze runs/audio-1h/samples.csv --out runs/audio-1h

判定只是“疑似”，不是根因结论：RSS 增长可能来自缓存预热、Java GC 周期、mmap 文件；
FD 增长也可能是合法连接池。SUSPECT 之后要用 dumpsys meminfo / showmap / lsof /
/proc/<pid>/fd 明细 / heapprofd 等做二次定位。
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from statistics import median
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

VERSION = "0.1.0"

CSV_FIELDS = [
    "ts", "elapsed_s", "target", "pid", "comm", "state", "cpu_pct_total", "cpu_pct_core",
    "rss_kb", "swap_kb", "threads", "fds", "pss_kb", "sys_mem_avail_kb", "note",
]

METRICS = ["rss_kb", "pss_kb", "swap_kb", "fds", "threads"]

# 默认阈值：可通过命令行覆盖。相对增长按“后段中位数 / 前段中位数 - 1”计。
DEFAULT_THRESHOLDS = {
    "rss_kb": {"rel": 0.05, "abs": 2048, "r2": 0.6},     # +5% 且 +2MB
    "pss_kb": {"rel": 0.05, "abs": 2048, "r2": 0.6},
    "swap_kb": {"rel": 0.20, "abs": 4096, "r2": 0.6},
    "fds": {"rel": 0.10, "abs": 8, "r2": 0.6},            # +10% 且 +8 个
    "threads": {"rel": 0.20, "abs": 4, "r2": 0.6},
}


# --------------------------------------------------------------------------- runners
class Runner:
    """在目标上执行一段 sh 脚本，返回 stdout 文本。"""

    def run(self, script: str, timeout: float = 30.0) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def describe(self) -> str:  # pragma: no cover - interface
        raise NotImplementedError


class LocalRunner(Runner):
    def run(self, script: str, timeout: float = 30.0) -> str:
        p = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                           timeout=timeout, errors="replace")
        return p.stdout

    def describe(self) -> str:
        return "local"


class AdbRunner(Runner):
    def __init__(self, serial: Optional[str] = None, adb: str = "adb"):
        self.serial = serial
        self.adb = adb

    def _base(self) -> List[str]:
        cmd = [self.adb]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd

    def run(self, script: str, timeout: float = 30.0) -> str:
        # adb shell 会把参数拼接后交给设备端 sh；整体加引号避免本机 shell 展开
        p = subprocess.run(self._base() + ["shell", script], capture_output=True, text=True,
                           timeout=timeout, errors="replace")
        if p.returncode != 0 and not p.stdout:
            raise RuntimeError(f"adb shell failed rc={p.returncode}: {p.stderr.strip()[:300]}")
        return p.stdout

    def describe(self) -> str:
        return "adb"


# --------------------------------------------------------------------------- parsing
def parse_proc_stat(line: str) -> Optional[dict]:
    """解析 /proc/<pid>/stat。comm 可能包含空格和括号，以最后一个 ')' 切分。"""
    line = line.strip()
    if not line or "(" not in line or ")" not in line:
        return None
    lp = line.index("(")
    rp = line.rindex(")")
    try:
        pid = int(line[:lp].strip())
    except ValueError:
        return None
    comm = line[lp + 1:rp]
    rest = line[rp + 1:].split()
    # rest[0]=state(3)  utime=14 -> rest[11], stime=15 -> rest[12], num_threads=20 -> rest[17]
    if len(rest) < 18:
        return None
    try:
        return {
            "pid": pid,
            "comm": comm,
            "state": rest[0],
            "utime": int(rest[11]),
            "stime": int(rest[12]),
            "threads": int(rest[17]),
        }
    except ValueError:
        return None


def parse_cpu_total(line: str) -> Optional[int]:
    """/proc/stat 首行 'cpu  user nice system idle iowait irq softirq steal ...' -> 总 jiffies。"""
    parts = line.split()
    if not parts or parts[0] != "cpu":
        return None
    try:
        vals = [int(x) for x in parts[1:9]]  # 不计 guest/guest_nice（已含在 user/nice 中）
    except ValueError:
        return None
    return sum(vals)


def parse_kv_kb(text: str, keys: Iterable[str]) -> Dict[str, Optional[int]]:
    out: Dict[str, Optional[int]] = {k: None for k in keys}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        if k in out:
            tok = v.strip().split()
            if tok:
                try:
                    out[k] = int(tok[0])
                except ValueError:
                    pass
    return out


def parse_dumpsys_pss(text: str) -> Optional[int]:
    """从 `dumpsys meminfo <pid>` 输出中取 TOTAL PSS（KB）。兼容 'TOTAL PSS:' 与表格 'TOTAL' 行。"""
    for line in text.splitlines():
        s = line.strip()
        if s.upper().startswith("TOTAL PSS:"):
            tok = s.split(":", 1)[1].split()
            if tok and tok[0].isdigit():
                return int(tok[0])
    for line in text.splitlines():
        tok = line.split()
        if len(tok) >= 2 and tok[0] == "TOTAL" and tok[1].isdigit():
            return int(tok[1])
    return None


# --------------------------------------------------------------------------- sampling
SAMPLE_SCRIPT = r"""
for p in {pids}; do
  echo "@@P $p"
  cat /proc/$p/stat 2>/dev/null
  grep -E '^(VmRSS|VmSwap|Threads):' /proc/$p/status 2>/dev/null
  if fds=$(ls "/proc/$p/fd" 2>/dev/null); then
    echo "FD $(printf '%s' "$fds" | awk 'END {{ print NR }}')"
  else
    echo "FD -"
  fi
done
echo "@@S"
head -1 /proc/stat
grep -c '^cpu[0-9]' /proc/stat
grep -E '^(MemTotal|MemAvailable):' /proc/meminfo
"""

RESOLVE_SCRIPT = r"""
for n in {names}; do
  r=$(pidof "$n" 2>/dev/null)
  if [ -z "$r" ]; then
    r=$(for d in /proc/[0-9]*; do c=$(cat $d/cmdline 2>/dev/null | tr '\000' ' ' | cut -d' ' -f1); b=${{c##*/}}; if [ "$b" = "$n" ] || [ "$c" = "$n" ]; then echo ${{d#/proc/}}; fi; done | tr '\n' ' ')
  fi
  echo "@@N $n $r"
done
"""

LIST_SCRIPT = r"""
for d in /proc/[0-9]*; do
  p=${d#/proc/}
  r=$(grep -E '^VmRSS:' $d/status 2>/dev/null | awk '{print $2}')
  [ -n "$r" ] || continue
  c=$(cat $d/cmdline 2>/dev/null | tr '\000' ' ' | cut -c1-80)
  [ -n "$c" ] || c=$(cat $d/comm 2>/dev/null)
  echo "$r $p $c"
done
"""


@dataclass
class Target:
    spec: str              # "pid:123" 或 "name:audioserver"
    name: Optional[str]
    pid: Optional[int]
    last_ticks: Optional[int] = None
    last_total: Optional[int] = None
    restarts: int = 0


def parse_sample_output(text: str) -> Tuple[Dict[int, dict], dict]:
    procs: Dict[int, dict] = {}
    sysinfo: dict = {"cpu_total": None, "ncpu": None, "MemTotal": None, "MemAvailable": None}
    cur: Optional[int] = None
    section = None
    sys_lines: List[str] = []
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if line.startswith("@@P "):
            section = "P"
            try:
                cur = int(line.split()[1])
            except (IndexError, ValueError):
                cur = None
            if cur is not None:
                procs[cur] = {"stat": None, "rss_kb": None, "swap_kb": None,
                              "threads_status": None, "fds": None}
            continue
        if line.startswith("@@S"):
            section = "S"
            cur = None
            continue
        if section == "P" and cur is not None:
            d = procs[cur]
            if line.startswith("FD "):
                v = line[3:].strip()
                d["fds"] = int(v) if v.isdigit() else None
            elif line.startswith("VmRSS:") or line.startswith("VmSwap:") or line.startswith("Threads:"):
                kv = parse_kv_kb(line, ["VmRSS", "VmSwap", "Threads"])
                if kv["VmRSS"] is not None:
                    d["rss_kb"] = kv["VmRSS"]
                if kv["VmSwap"] is not None:
                    d["swap_kb"] = kv["VmSwap"]
                if kv["Threads"] is not None:
                    d["threads_status"] = kv["Threads"]
            elif d["stat"] is None:
                st = parse_proc_stat(line)
                if st and st["pid"] == cur:
                    d["stat"] = st
        elif section == "S":
            sys_lines.append(line)
    for line in sys_lines:
        if line.startswith("cpu "):
            sysinfo["cpu_total"] = parse_cpu_total(line)
        elif line.strip().isdigit():
            sysinfo["ncpu"] = int(line.strip())
        else:
            kv = parse_kv_kb(line, ["MemTotal", "MemAvailable"])
            for k, v in kv.items():
                if v is not None:
                    sysinfo[k] = v
    return procs, sysinfo


def resolve_names(runner: Runner, names: Sequence[str]) -> Dict[str, List[int]]:
    if not names:
        return {}
    quoted = " ".join(shlex.quote(n) for n in names)
    out = runner.run(RESOLVE_SCRIPT.format(names=quoted))
    res: Dict[str, List[int]] = {n: [] for n in names}
    for line in out.splitlines():
        if line.startswith("@@N "):
            parts = line.split()
            if len(parts) >= 2:
                n = parts[1]
                pids = []
                for t in parts[2:]:
                    if t.isdigit():
                        pids.append(int(t))
                if n in res:
                    res[n] = sorted(set(pids))
    return res


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sample_loop(runner: Runner, pids: Sequence[int], names: Sequence[str], interval: float,
                duration: float, out_dir: str, pss_every: int = 0, quiet: bool = False,
                max_samples: Optional[int] = None) -> str:
    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, "samples.csv")
    events_path = os.path.join(out_dir, "events.jsonl")
    open(events_path, "w").close()  # 每次采样重新开始，不混入同目录上一次的事件
    meta = {
        "tool": "devmon", "version": VERSION, "runner": runner.describe(), "pids": list(pids),
        "names": list(names), "interval_s": interval, "duration_s": duration,
        "pss_every": pss_every, "started_at": now_iso(),
    }
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    targets: List[Target] = [Target(spec=f"pid:{p}", name=None, pid=p) for p in pids]
    resolved = resolve_names(runner, names)
    for n in names:
        found = resolved.get(n, [])
        if len(found) > 1:
            _event(events_path, "multiple_pids", target=f"name:{n}", pids=found,
                   detail="同名多进程，逐个跟踪")
            for p in found:
                targets.append(Target(spec=f"name:{n}#{p}", name=n, pid=p))
        else:
            targets.append(Target(spec=f"name:{n}", name=n, pid=found[0] if found else None))
            if not found:
                _event(events_path, "not_found", target=f"name:{n}")

    start = time.monotonic()
    n_samples = 0
    with open(csv_path, "w", newline="", encoding="utf-8") as fcsv:
        w = csv.DictWriter(fcsv, fieldnames=CSV_FIELDS)
        w.writeheader()
        while True:
            t0 = time.monotonic()
            elapsed = t0 - start
            if elapsed > duration or (max_samples is not None and n_samples >= max_samples):
                break
            # 名称目标：进程消失或 PID 变化时重新解析
            live_pids = [t.pid for t in targets if t.pid is not None]
            try:
                out = runner.run(SAMPLE_SCRIPT.format(pids=" ".join(str(p) for p in live_pids) or "0"))
            except Exception as e:  # 设备掉线等
                _event(events_path, "sample_error", detail=str(e)[:300])
                time.sleep(interval)
                continue
            procs, sysinfo = parse_sample_output(out)
            ts = now_iso()
            missing_names = []
            for t in targets:
                row = {k: "" for k in CSV_FIELDS}
                row.update(ts=ts, elapsed_s=f"{elapsed:.1f}", target=t.spec,
                           sys_mem_avail_kb=_s(sysinfo.get("MemAvailable")))
                d = procs.get(t.pid) if t.pid is not None else None
                st = d["stat"] if d else None
                if st is None:
                    row.update(pid=_s(t.pid), state="GONE", note="process not found")
                    if t.name and "#" not in t.spec:
                        missing_names.append(t)
                    t.last_ticks = t.last_total = None
                    w.writerow(row)
                    continue
                ticks = st["utime"] + st["stime"]
                total = sysinfo.get("cpu_total")
                cpu_total_pct = cpu_core_pct = None
                if t.last_ticks is not None and total is not None and t.last_total is not None:
                    dt = total - t.last_total
                    if dt > 0:
                        cpu_total_pct = 100.0 * (ticks - t.last_ticks) / dt
                        ncpu = sysinfo.get("ncpu") or 1
                        cpu_core_pct = cpu_total_pct * ncpu
                t.last_ticks, t.last_total = ticks, total
                pss = None
                if pss_every and n_samples % pss_every == 0:
                    try:
                        pss = parse_dumpsys_pss(runner.run(f"dumpsys meminfo {t.pid}", timeout=60))
                    except Exception as e:
                        _event(events_path, "pss_error", target=t.spec, detail=str(e)[:200])
                row.update(
                    pid=t.pid, comm=st["comm"], state=st["state"],
                    cpu_pct_total=_f(cpu_total_pct), cpu_pct_core=_f(cpu_core_pct),
                    rss_kb=_s(d["rss_kb"]), swap_kb=_s(d["swap_kb"]),
                    threads=_s(d["threads_status"] if d["threads_status"] is not None else st["threads"]),
                    fds=_s(d["fds"]), pss_kb=_s(pss),
                    note="" if d["fds"] is not None else "fd unreadable (need root/same uid)",
                )
                w.writerow(row)
            if missing_names:
                res = resolve_names(runner, [t.name for t in missing_names])
                for t in missing_names:
                    new = res.get(t.name, [])
                    if new:
                        old = t.pid
                        t.pid = new[0]
                        if old is not None and old != t.pid:
                            t.restarts += 1
                            _event(events_path, "restart", target=t.spec, old_pid=old, new_pid=t.pid)
                        elif old is None:
                            _event(events_path, "appeared", target=t.spec, pid=t.pid)
                    elif t.pid is not None:
                        _event(events_path, "gone", target=t.spec, pid=t.pid)
                        t.pid = None
            fcsv.flush()
            n_samples += 1
            if not quiet:
                live = sum(1 for t in targets if t.pid is not None)
                print(f"[{ts}] sample {n_samples} elapsed {elapsed:.0f}s live targets {live}/{len(targets)}",
                      file=sys.stderr)
            sleep = interval - (time.monotonic() - t0)
            if sleep > 0:
                time.sleep(sleep)
    meta["finished_at"] = now_iso()
    meta["samples"] = n_samples
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return csv_path


def _event(path: str, kind: str, **kw) -> None:
    rec = {"ts": now_iso(), "event": kind, **kw}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _s(v) -> str:
    return "" if v is None else str(v)


def _f(v: Optional[float]) -> str:
    return "" if v is None else f"{v:.2f}"


# --------------------------------------------------------------------------- analysis
def linreg(xs: Sequence[float], ys: Sequence[float]) -> Tuple[float, float, float]:
    """返回 (slope, intercept, r2)。"""
    n = len(xs)
    if n < 2:
        return 0.0, ys[0] if ys else 0.0, 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    if sxx == 0:
        return 0.0, my, 0.0
    slope = sxy / sxx
    intercept = my - slope * mx
    r2 = 0.0 if syy == 0 else (sxy * sxy) / (sxx * syy)
    return slope, intercept, r2


@dataclass
class MetricResult:
    metric: str
    n: int
    first: Optional[float] = None
    last: Optional[float] = None
    head_median: Optional[float] = None
    tail_median: Optional[float] = None
    growth_abs: Optional[float] = None
    growth_rel: Optional[float] = None
    slope_per_hour: Optional[float] = None
    r2: Optional[float] = None
    max_value: Optional[float] = None
    verdict: str = "INSUFFICIENT_DATA"
    reason: str = ""
    series: List[Tuple[float, float]] = field(default_factory=list)


@dataclass
class TargetResult:
    target: str
    pids: List[str]
    comm: str
    samples: int
    gone_samples: int
    cpu_avg: Optional[float]
    cpu_max: Optional[float]
    metrics: List[MetricResult]
    verdict: str
    notes: List[str]


def analyze_series(metric: str, pts: List[Tuple[float, float]], th: dict,
                   warmup_frac: float = 0.1, min_points: int = 8,
                   min_span_s: float = 0.0) -> MetricResult:
    r = MetricResult(metric=metric, n=len(pts), series=pts)
    if len(pts) < min_points:
        r.reason = f"有效点 {len(pts)} < {min_points}"
        return r
    cut = int(len(pts) * warmup_frac)
    use = pts[cut:]
    if len(use) < min_points:
        use = pts
    xs = [p[0] for p in use]
    ys = [p[1] for p in use]
    span = xs[-1] - xs[0]
    if span <= 0 or span < min_span_s:
        r.reason = f"时间跨度 {span:.0f}s 不足"
        return r
    q = max(2, len(ys) // 4)
    r.first, r.last = ys[0], ys[-1]
    r.head_median = median(ys[:q])
    r.tail_median = median(ys[-q:])
    r.max_value = max(ys)
    r.growth_abs = r.tail_median - r.head_median
    grew_from_zero = r.head_median == 0 and r.growth_abs > 0
    if r.head_median:
        r.growth_rel = r.growth_abs / r.head_median
    elif not grew_from_zero:
        r.growth_rel = 0.0
    rel_text = "基线为零" if r.growth_rel is None else f"{r.growth_rel*100:+.1f}%"
    slope, _, r2 = linreg(xs, ys)
    r.slope_per_hour = slope * 3600.0
    r.r2 = r2
    rel_ok = grew_from_zero or (r.growth_rel is not None and r.growth_rel >= th["rel"])
    abs_ok = r.growth_abs >= th["abs"]
    trend_ok = slope > 0 and r2 >= th["r2"]
    if rel_ok and abs_ok and trend_ok:
        r.verdict = "SUSPECT_LEAK"
        r.reason = (f"后段中位比前段 {rel_text} / +{r.growth_abs:.0f}，"
                    f"线性斜率 {r.slope_per_hour:+.1f}/h，R²={r2:.2f}")
    elif rel_ok and abs_ok:
        r.verdict = "WATCH"
        r.reason = f"增长达阈值但趋势不线性（R²={r2:.2f}），可能是阶梯/周期性，建议延长采样"
    else:
        r.verdict = "PASS"
        r.reason = (f"增长 {rel_text} / {r.growth_abs:+.0f}，"
                    f"斜率 {r.slope_per_hour:+.1f}/h，R²={r2:.2f}")
    return r


def load_csv(path: str) -> List[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _num(v: str) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        number = float(v)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def analyze_rows(rows: List[dict], thresholds: Optional[dict] = None, warmup_frac: float = 0.1,
                 min_points: int = 8, min_span_s: float = 0.0) -> List[TargetResult]:
    th_all = {k: dict(v) for k, v in DEFAULT_THRESHOLDS.items()}
    if thresholds:
        for k, v in thresholds.items():
            th_all.setdefault(k, {}).update(v)
    groups: Dict[str, List[dict]] = {}
    for row in rows:
        groups.setdefault(row["target"], []).append(row)
    results = []
    for target, rs in groups.items():
        pids = []
        for r in rs:
            if r["pid"] and r["pid"] not in pids and r["state"] != "GONE":
                pids.append(r["pid"])
        live = [r for r in rs if r["state"] != "GONE"]
        comm = next((r["comm"] for r in live if r["comm"]), "")
        cpus = [_num(r["cpu_pct_core"]) for r in live]
        cpus = [c for c in cpus if c is not None]
        notes = []
        mres = []
        # 进程重启后 RSS 等会掉回基线，按 PID 分段只分析最长的一段，避免把重启误当“下降/正常”
        seg_pid = None
        if len(pids) > 1:
            counts = {p: sum(1 for r in live if r["pid"] == p) for p in pids}
            seg_pid = max(counts, key=counts.get)
            notes.append(f"进程重启 {len(pids)-1} 次（PID {' → '.join(pids)}），趋势仅按最长段 PID {seg_pid} 计算")
        seg = [r for r in live if seg_pid is None or r["pid"] == seg_pid]
        for m in METRICS:
            pts = []
            for r in seg:
                v = _num(r.get(m, ""))
                t = _num(r["elapsed_s"])
                if v is not None and t is not None:
                    pts.append((t, v))
            if not pts:
                continue
            mres.append(analyze_series(m, pts, th_all[m], warmup_frac, min_points, min_span_s))
        if any(r.get("note", "").startswith("fd unreadable") for r in live):
            notes.append("FD 不可读：需要 root / userdebug（adb root）或与目标同 UID，FD 指标缺失")
        gone = sum(1 for r in rs if r["state"] == "GONE")
        if gone:
            notes.append(f"{gone} 个采样点进程不存在（未启动 / 崩溃 / 重启间隙）")
        verdicts = [x.verdict for x in mres]
        if len(pids) > 1:
            verdict = "PROCESS_RESTARTED" if "SUSPECT_LEAK" not in verdicts else "SUSPECT_LEAK"
        elif "SUSPECT_LEAK" in verdicts:
            verdict = "SUSPECT_LEAK"
        elif "WATCH" in verdicts:
            verdict = "WATCH"
        elif verdicts and all(v == "INSUFFICIENT_DATA" for v in verdicts):
            verdict = "INSUFFICIENT_DATA"
        elif not verdicts:
            verdict = "NO_DATA"
        else:
            verdict = "PASS"
        results.append(TargetResult(
            target=target, pids=pids, comm=comm, samples=len(rs), gone_samples=gone,
            cpu_avg=(sum(cpus) / len(cpus)) if cpus else None, cpu_max=max(cpus) if cpus else None,
            metrics=mres, verdict=verdict, notes=notes))
    return results


# --------------------------------------------------------------------------- reporting
UNITS = {"rss_kb": "KB", "pss_kb": "KB", "swap_kb": "KB", "fds": "个", "threads": "个"}
LABEL = {"rss_kb": "RSS", "pss_kb": "PSS", "swap_kb": "Swap", "fds": "FD", "threads": "线程"}


def _fmt(v: Optional[float], nd: int = 0) -> str:
    if v is None:
        return "-"
    if isinstance(v, float) and math.isinf(v):
        return "inf"
    return f"{v:,.{nd}f}"


def write_reports(results: List[TargetResult], out_dir: str, csv_path: str, meta: Optional[dict] = None) -> Tuple[str, str, str]:
    os.makedirs(out_dir, exist_ok=True)
    js = os.path.join(out_dir, "analysis.json")
    md = os.path.join(out_dir, "REPORT.md")
    ht = os.path.join(out_dir, "report.html")
    payload = {
        "tool": "devmon", "version": VERSION, "generated_at": now_iso(), "source_csv": os.path.abspath(csv_path),
        "meta": meta or {},
        "overall": overall_verdict(results),
        "targets": [{
            "target": r.target, "pids": r.pids, "comm": r.comm, "samples": r.samples,
            "gone_samples": r.gone_samples, "cpu_avg_core_pct": r.cpu_avg, "cpu_max_core_pct": r.cpu_max,
            "verdict": r.verdict, "notes": r.notes,
            "metrics": [{k: getattr(m, k) for k in (
                "metric", "n", "first", "last", "head_median", "tail_median", "growth_abs", "growth_rel",
                "slope_per_hour", "r2", "max_value", "verdict", "reason")} for m in r.metrics],
        } for r in results],
    }
    with open(js, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, allow_nan=False)

    L = [f"# devmon 资源趋势报告", "",
         f"- 总体结论：**{payload['overall']}**",
         f"- 数据：`{os.path.abspath(csv_path)}`",
         f"- 生成：{payload['generated_at']}（devmon {VERSION}）"]
    if meta:
        L.append(f"- 采样：{meta.get('runner')}，间隔 {meta.get('interval_s')}s，计划时长 {meta.get('duration_s')}s，"
                 f"实际 {meta.get('samples', '?')} 轮，{meta.get('started_at')} → {meta.get('finished_at', '?')}")
    L += ["", "> 判定为“疑似”，不是根因结论。SUSPECT_LEAK 需要二次定位（见文末）。", "",
          "| 目标 | 进程 | PID | 结论 | CPU 均值/峰值（单核%） | 说明 |", "|---|---|---|---|---|---|"]
    for r in results:
        L.append(f"| `{r.target}` | {r.comm or '-'} | {', '.join(r.pids) or '-'} | **{r.verdict}** | "
                 f"{_fmt(r.cpu_avg,1)} / {_fmt(r.cpu_max,1)} | {'；'.join(r.notes) or '-'} |")
    for r in results:
        L += ["", f"## {r.target}（{r.comm or '?'}）— {r.verdict}", "",
              "| 指标 | 点数 | 前段中位 | 后段中位 | 增长 | 斜率/小时 | R² | 判定 | 依据 |",
              "|---|---|---|---|---|---|---|---|---|"]
        for m in r.metrics:
            rel = "-" if m.growth_rel is None else f"{m.growth_rel*100:+.1f}%"
            L.append(f"| {LABEL[m.metric]}（{UNITS[m.metric]}） | {m.n} | {_fmt(m.head_median)} | {_fmt(m.tail_median)} | "
                     f"{_fmt(m.growth_abs)} ({rel}) | {_fmt(m.slope_per_hour,1)} | {_fmt(m.r2,2)} | {m.verdict} | {m.reason} |")
    L += ["", "## SUSPECT 之后怎么定位", "",
          "- 内存：`dumpsys meminfo <pid>` 看 Native Heap / Java Heap / Graphics 哪一项在涨；"
          "`showmap <pid>` 或 `cat /proc/<pid>/smaps` 看具体映射；native 泄漏用 heapprofd（Perfetto）或 malloc debug。",
          "- FD：`ls -l /proc/<pid>/fd` 两次对比，看新增的是 socket、pipe、anon_inode 还是文件；"
          "`lsof -p <pid>`（设备上有的话）。",
          "- 线程：`ls /proc/<pid>/task` + `cat /proc/<pid>/task/*/comm | sort | uniq -c` 看哪类线程在增加。",
          "- 复现：缩短到单一操作循环（例如反复打开/关闭音频流 N 次）再采样，确认增长与操作次数成正比。"]
    with open(md, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")

    with open(ht, "w", encoding="utf-8") as f:
        f.write(_html(results, payload))
    return md, ht, js


def overall_verdict(results: List[TargetResult]) -> str:
    vs = [r.verdict for r in results]
    for v in ("SUSPECT_LEAK", "PROCESS_RESTARTED", "WATCH", "INSUFFICIENT_DATA", "NO_DATA"):
        if v in vs:
            return v
    return "PASS" if vs else "NO_DATA"


def _svg(series: List[Tuple[float, float]], w: int = 520, h: int = 120) -> str:
    if len(series) < 2:
        return "<svg width='%d' height='%d'></svg>" % (w, h)
    xs = [p[0] for p in series]
    ys = [p[1] for p in series]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    if y1 == y0:
        y1 = y0 + 1
    if x1 == x0:
        x1 = x0 + 1
    pad = 6
    def px(x): return pad + (x - x0) / (x1 - x0) * (w - 2 * pad)
    def py(y): return h - pad - (y - y0) / (y1 - y0) * (h - 2 * pad)
    pts = " ".join(f"{px(x):.1f},{py(y):.1f}" for x, y in series)
    slope, icpt, _ = linreg(xs, ys)
    tl = f"<line x1='{px(x0):.1f}' y1='{py(icpt + slope * x0):.1f}' x2='{px(x1):.1f}' y2='{py(icpt + slope * x1):.1f}' class='trend'/>"
    return (f"<svg viewBox='0 0 {w} {h}' width='100%' height='{h}' role='img'>"
            f"<polyline points='{pts}' class='line'/>{tl}"
            f"<text x='{pad}' y='12' class='ax'>{_fmt(y1)}</text><text x='{pad}' y='{h-2}' class='ax'>{_fmt(y0)}</text>"
            f"<text x='{w-pad}' y='{h-2}' text-anchor='end' class='ax'>{x1:.0f}s</text></svg>")


def _html(results: List[TargetResult], payload: dict) -> str:
    color = {"SUSPECT_LEAK": "#c0392b", "WATCH": "#b9770e", "PROCESS_RESTARTED": "#8e44ad",
             "PASS": "#1e8449", "INSUFFICIENT_DATA": "#7f8c8d", "NO_DATA": "#7f8c8d"}
    parts = ["<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'><title>devmon 报告</title>",
             "<meta name='viewport' content='width=device-width,initial-scale=1'>",
             "<style>body{font:14px/1.5 -apple-system,'PingFang SC',sans-serif;margin:24px;max-width:1100px;color:#222}"
             "h1{font-size:20px}h2{font-size:16px;margin-top:28px}table{border-collapse:collapse;width:100%;margin:8px 0}"
             "td,th{border:1px solid #ddd;padding:4px 6px;text-align:left;font-size:13px}th{background:#f5f5f5}"
             ".b{display:inline-block;padding:1px 8px;border-radius:10px;color:#fff;font-weight:600}"
             ".card{border:1px solid #e5e5e5;border-radius:8px;padding:10px 12px;margin:10px 0}"
             ".line{fill:none;stroke:#2e86c1;stroke-width:1.5}.trend{stroke:#c0392b;stroke-dasharray:4 3;stroke-width:1}"
             ".ax{font-size:10px;fill:#888}.muted{color:#777}"
             "@media (prefers-color-scheme:dark){body{background:#161616;color:#ddd}th{background:#222}td,th{border-color:#333}.card{border-color:#333}}"
             "</style></head><body>"]
    ov = payload["overall"]
    parts.append(f"<h1>devmon 资源趋势报告 <span class='b' style='background:{color.get(ov,'#555')}'>{html.escape(ov)}</span></h1>")
    parts.append(f"<p class='muted'>数据 {html.escape(payload['source_csv'])} · 生成 {html.escape(payload['generated_at'])} · "
                 "判定为“疑似”，需二次定位</p>")
    for r in results:
        parts.append(f"<h2>{html.escape(r.target)} · {html.escape(r.comm or '?')} · PID {html.escape(', '.join(r.pids) or '-')} "
                     f"<span class='b' style='background:{color.get(r.verdict,'#555')}'>{r.verdict}</span></h2>")
        parts.append(f"<p>CPU（单核%）均值 {_fmt(r.cpu_avg,1)} / 峰值 {_fmt(r.cpu_max,1)}；采样 {r.samples}，缺失 {r.gone_samples}</p>")
        for n in r.notes:
            parts.append(f"<p class='muted'>· {html.escape(n)}</p>")
        for m in r.metrics:
            parts.append(f"<div class='card'><b>{LABEL[m.metric]}（{UNITS[m.metric]}）</b> "
                         f"<span class='b' style='background:{color.get(m.verdict,'#555')}'>{m.verdict}</span> "
                         f"<span class='muted'>{html.escape(m.reason)}</span>{_svg(m.series)}</div>")
    parts.append("<p class='muted'>蓝线为采样值，红色虚线为线性趋势。</p></body></html>")
    return "".join(parts)


# --------------------------------------------------------------------------- CLI
def build_runner(args) -> Runner:
    if args.adb:
        return AdbRunner(serial=args.serial, adb=args.adb_path)
    return LocalRunner()


def cmd_list(args) -> int:
    runner = build_runner(args)
    out = runner.run(LIST_SCRIPT, timeout=60)
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2] if len(parts) > 2 else ""))
    rows.sort(reverse=True)
    print(f"{'RSS_KB':>10}  {'PID':>7}  CMD")
    for rss, pid, cmd in rows[: args.top]:
        print(f"{rss:>10}  {pid:>7}  {cmd}")
    return 0


def _thresholds_from_args(args) -> dict:
    th = {}
    for spec in args.threshold or []:
        # metric:rel:abs[:r2]  例如 rss_kb:0.03:1024
        parts = spec.split(":")
        if len(parts) < 3 or parts[0] not in DEFAULT_THRESHOLDS:
            raise SystemExit(f"bad --threshold {spec!r}; 格式 metric:rel:abs[:r2]，metric∈{list(DEFAULT_THRESHOLDS)}")
        d = {"rel": float(parts[1]), "abs": float(parts[2])}
        if len(parts) > 3:
            d["r2"] = float(parts[3])
        th[parts[0]] = d
    return th


def cmd_sample(args) -> int:
    if not args.pid and not args.name:
        raise SystemExit("需要至少一个 --pid 或 --name")
    runner = build_runner(args)
    csv_path = sample_loop(runner, args.pid or [], args.name or [], args.interval, args.duration,
                           args.out, pss_every=args.pss_every, quiet=args.quiet)
    meta = json.load(open(os.path.join(args.out, "meta.json"), encoding="utf-8"))
    results = analyze_rows(load_csv(csv_path), _thresholds_from_args(args), args.warmup, args.min_points)
    md, ht, js = write_reports(results, args.out, csv_path, meta)
    print(f"overall={overall_verdict(results)}\n{md}\n{ht}\n{js}")
    return 2 if overall_verdict(results) == "SUSPECT_LEAK" and args.fail_on_suspect else 0


def cmd_analyze(args) -> int:
    rows = load_csv(args.csv)
    meta = None
    mp = os.path.join(os.path.dirname(os.path.abspath(args.csv)), "meta.json")
    if os.path.exists(mp):
        meta = json.load(open(mp, encoding="utf-8"))
    results = analyze_rows(rows, _thresholds_from_args(args), args.warmup, args.min_points)
    out = args.out or os.path.dirname(os.path.abspath(args.csv))
    md, ht, js = write_reports(results, out, args.csv, meta)
    print(f"overall={overall_verdict(results)}\n{md}\n{ht}\n{js}")
    return 2 if overall_verdict(results) == "SUSPECT_LEAK" and args.fail_on_suspect else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="aiqe-devmon", description=__doc__.split("\n")[0])
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_target_opts(p):
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--adb", action="store_true", help="通过 adb shell 采样（Android / 车机）")
        g.add_argument("--local", action="store_true", help="本机 Linux（读 /proc）")
        p.add_argument("--serial", help="adb 设备序列号（多设备时）")
        p.add_argument("--adb-path", default="adb")

    def add_analysis_opts(p):
        p.add_argument("--warmup", type=float, default=0.1, help="丢弃前 N 比例作为预热（默认 0.1）")
        p.add_argument("--min-points", type=int, default=8)
        p.add_argument("--threshold", action="append", help="覆盖阈值 metric:rel:abs[:r2]，可重复")
        p.add_argument("--fail-on-suspect", action="store_true", help="出现 SUSPECT_LEAK 时退出码 2（用于 CI/Jenkins）")

    p = sub.add_parser("list", help="列出目标上 RSS 最高的进程")
    add_target_opts(p)
    p.add_argument("--top", type=int, default=30)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("sample", help="采样并在结束后自动分析")
    add_target_opts(p)
    p.add_argument("--pid", type=int, action="append")
    p.add_argument("--name", action="append", help="进程名（pidof 名或 cmdline 首段），可重复")
    p.add_argument("--interval", type=float, default=5.0)
    p.add_argument("--duration", type=float, default=600.0, help="秒")
    p.add_argument("--pss-every", type=int, default=0, help="每 N 轮额外取一次 dumpsys meminfo PSS（Android，较慢）；0=关闭")
    p.add_argument("--out", required=True)
    p.add_argument("--quiet", action="store_true")
    add_analysis_opts(p)
    p.set_defaults(func=cmd_sample)

    p = sub.add_parser("analyze", help="对已有 samples.csv 重新分析")
    p.add_argument("csv")
    p.add_argument("--out")
    add_analysis_opts(p)
    p.set_defaults(func=cmd_analyze)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
