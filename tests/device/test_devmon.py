import os, subprocess, sys, time, json, tempfile, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
from AIQE.device import devmon as D


class ParseTests(unittest.TestCase):
    def test_stat_comm_with_spaces_and_parens(self):
        line = "1234 (my (weird) proc) S 1 1234 1234 0 -1 4194560 100 0 0 0 250 50 0 0 20 0 7 0 100 1000 200 18446744073709551615"
        st = D.parse_proc_stat(line)
        self.assertEqual(st["pid"], 1234)
        self.assertEqual(st["comm"], "my (weird) proc")
        self.assertEqual(st["state"], "S")
        self.assertEqual((st["utime"], st["stime"], st["threads"]), (250, 50, 7))

    def test_stat_garbage(self):
        self.assertIsNone(D.parse_proc_stat("cat: /proc/9/stat: No such file"))
        self.assertIsNone(D.parse_proc_stat(""))

    def test_cpu_total(self):
        self.assertEqual(D.parse_cpu_total("cpu  10 0 5 100 1 0 0 0 0 0"), 116)
        self.assertIsNone(D.parse_cpu_total("cpu0 1 2 3"))

    def test_dumpsys_pss(self):
        self.assertEqual(D.parse_dumpsys_pss("        TOTAL PSS:    52344            TOTAL RSS:  90000"), 52344)
        table = "                   Pss  Private\n        TOTAL    41234    30000    100"
        self.assertEqual(D.parse_dumpsys_pss(table), 41234)
        self.assertIsNone(D.parse_dumpsys_pss("No process found for: 99"))

    def test_sample_output(self):
        out = ("@@P 42\n42 (audioserver) S 1 42 42 0 -1 0 0 0 0 0 30 10 0 0 20 0 12 0 1 1 1 1\n"
               "VmRSS:\t   20480 kB\nVmSwap:\t       0 kB\nThreads:\t12\nFD 57\n"
               "@@P 43\nFD -\n@@S\ncpu  100 0 50 1000 0 0 0 0 0 0\n4\nMemTotal: 8000000 kB\nMemAvailable: 3000000 kB\n")
        procs, sysinfo = D.parse_sample_output(out)
        self.assertEqual(procs[42]["rss_kb"], 20480)
        self.assertEqual(procs[42]["fds"], 57)
        self.assertEqual(procs[42]["stat"]["comm"], "audioserver")
        self.assertIsNone(procs[43]["stat"])
        self.assertIsNone(procs[43]["fds"])
        self.assertEqual(sysinfo["ncpu"], 4)
        self.assertEqual(sysinfo["cpu_total"], 1150)
        self.assertEqual(sysinfo["MemAvailable"], 3000000)

    def test_adb_description_omits_serial(self):
        self.assertEqual(D.AdbRunner(serial="SERIAL123").describe(), "adb")


def rows_from(series, metric="rss_kb", pid="1", target="pid:1", step=10.0):
    rows = []
    for i, v in enumerate(series):
        r = {k: "" for k in D.CSV_FIELDS}
        r.update(ts="", elapsed_s=str(i * step), target=target, pid=pid, comm="x", state="S")
        r[metric] = str(v)
        rows.append(r)
    return rows


class AnalysisTests(unittest.TestCase):
    def verdict(self, series, metric="rss_kb"):
        res = D.analyze_rows(rows_from(series, metric))
        return res[0].verdict, res[0].metrics[0]

    def test_linear_leak(self):
        v, m = self.verdict([100000 + 500 * i for i in range(60)])
        self.assertEqual(v, "SUSPECT_LEAK")
        self.assertGreater(m.r2, 0.99)
        self.assertAlmostEqual(m.slope_per_hour, 500 / 10 * 3600, delta=1)

    def test_flat_with_noise_passes(self):
        import random
        random.seed(1)
        v, _ = self.verdict([100000 + random.randint(-800, 800) for _ in range(60)])
        self.assertEqual(v, "PASS")

    def test_step_then_flat_is_not_linear_leak(self):
        series = [100000] * 10 + [130000] * 50   # 预热阶段后的一次性增长
        v, m = self.verdict(series)
        self.assertNotEqual(v, "SUSPECT_LEAK")

    def test_small_absolute_growth_ignored(self):
        v, _ = self.verdict([1000 + 5 * i for i in range(60)])  # +30%，但只 +300KB
        self.assertEqual(v, "PASS")

    def test_fd_leak(self):
        v, m = self.verdict([40 + i for i in range(60)], metric="fds")
        self.assertEqual(v, "SUSPECT_LEAK")

    def test_zero_baseline_reports_growth_as_strict_json(self):
        results = D.analyze_rows(rows_from([0] * 15 + list(range(1, 46)), "fds"))
        self.assertEqual(results[0].verdict, "SUSPECT_LEAK")
        with tempfile.TemporaryDirectory() as out:
            _, _, path = D.write_reports(results, out, "samples.csv")
            with open(path, encoding="utf-8") as report:
                payload = json.load(report, parse_constant=self.fail)
        metric = payload["targets"][0]["metrics"][0]
        self.assertEqual(metric["head_median"], 0)
        self.assertIsNone(metric["growth_rel"])

    def test_insufficient(self):
        v, _ = self.verdict([1, 2, 3])
        self.assertEqual(v, "INSUFFICIENT_DATA")

    def test_restart_segmented(self):
        rows = rows_from([100000 + 100 * i for i in range(30)], pid="10", target="name:svc")
        rows += rows_from([90000] * 40, pid="11", target="name:svc")
        for i, r in enumerate(rows):
            r["elapsed_s"] = str(i * 10.0)
        res = D.analyze_rows(rows)[0]
        self.assertEqual(res.verdict, "PROCESS_RESTARTED")
        self.assertTrue(any("重启" in n for n in res.notes))

    def test_threshold_override(self):
        rows = rows_from([1000 + 5 * i for i in range(60)])
        res = D.analyze_rows(rows, {"rss_kb": {"rel": 0.1, "abs": 100}})
        self.assertEqual(res[0].verdict, "SUSPECT_LEAK")


@unittest.skipUnless(os.path.exists("/proc/self/stat"), "需要 Linux /proc")
class EndToEndLocal(unittest.TestCase):
    def test_fd_listing_failure_is_missing_data(self):
        script = 'ls() { return 1; }\n' + D.SAMPLE_SCRIPT.format(pids="$$")
        processes, _ = D.parse_sample_output(D.LocalRunner().run(script))
        self.assertEqual(len(processes), 1)
        self.assertIsNone(next(iter(processes.values()))["fds"])

    def test_leak_vs_flat_real_processes(self):
        leak = subprocess.Popen([sys.executable, os.path.join(HERE, "leaker.py"), "leak"])
        flat = subprocess.Popen([sys.executable, os.path.join(HERE, "leaker.py"), "flat"])
        try:
            time.sleep(0.5)
            out = tempfile.mkdtemp(prefix="devmon-e2e-")
            rc = D.main(["sample", "--local", "--pid", str(leak.pid), "--pid", str(flat.pid),
                         "--interval", "0.5", "--duration", "12", "--out", out, "--quiet"])
            self.assertEqual(rc, 0)
            a = json.load(open(os.path.join(out, "analysis.json"), encoding="utf-8"))
            by = {t["target"]: t for t in a["targets"]}
            lt = by[f"pid:{leak.pid}"]
            ft = by[f"pid:{flat.pid}"]
            self.assertEqual(lt["verdict"], "SUSPECT_LEAK", json.dumps(lt, ensure_ascii=False)[:800])
            leaked = {m["metric"] for m in lt["metrics"] if m["verdict"] == "SUSPECT_LEAK"}
            self.assertTrue({"rss_kb", "fds"} <= leaked, leaked)
            self.assertEqual(ft["verdict"], "PASS", json.dumps(ft, ensure_ascii=False)[:800])
            for f in ("samples.csv", "REPORT.md", "report.html", "meta.json"):
                self.assertTrue(os.path.exists(os.path.join(out, f)))
            self.__class__.out_dir = out
        finally:
            leak.kill(); flat.kill()

    def test_name_target_and_restart(self):
        with tempfile.TemporaryDirectory(prefix="dv-") as out:
            name = os.path.basename(out)
            # Set argv[0] without renaming a multicall coreutils binary.
            command = [os.path.join(out, name), "-c", "import time; time.sleep(300)"]
            processes = [subprocess.Popen(command, executable=sys.executable)]

            class RestartAfterFirstSample(D.LocalRunner):
                def run(self, script, timeout=30):
                    output = super().run(script, timeout=timeout)
                    if len(processes) == 1 and script == D.SAMPLE_SCRIPT.format(pids=str(processes[0].pid)):
                        processes[0].terminate()
                        processes[0].wait()
                        processes.append(subprocess.Popen(command, executable=sys.executable))
                    return output

            try:
                self.assertEqual(D.resolve_names(D.LocalRunner(), [name]), {name: [processes[0].pid]})
                D.sample_loop(RestartAfterFirstSample(), [], [name], 0.01, 10, out, quiet=True, max_samples=3)
                with open(os.path.join(out, "events.jsonl"), encoding="utf-8") as log:
                    events = [json.loads(line) for line in log]
                restarts = [(event["old_pid"], event["new_pid"]) for event in events if event["event"] == "restart"]
                self.assertEqual(len(processes), 2, events)
                self.assertEqual(restarts, [(processes[0].pid, processes[1].pid)], events)
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.terminate()
                    process.wait()


if __name__ == "__main__":
    unittest.main(verbosity=2)
