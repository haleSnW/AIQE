import json, os, subprocess, sys, tempfile, time
import pytest
from AIQE.contract import SourceType, CaseStatus, ContractViolation, validate_run
from AIQE.device import devmon as D
from AIQE.device.to_result import convert, main

HERE = os.path.dirname(os.path.abspath(__file__))


def _analysis(targets, overall="PASS"):
    return {"tool": "devmon", "version": D.VERSION, "generated_at": "2026-11-04T12:00:00+08:00",
            "meta": {"runner": "adb:SERIAL123", "interval_s": 5, "samples": 60,
                     "started_at": "2026-11-04T11:55:00+08:00", "finished_at": "2026-11-04T12:00:00+08:00"},
            "overall": overall, "targets": targets}


def _target(name, verdicts, pids=("10",), gone=0):
    return {"target": name, "pids": list(pids), "comm": "x", "samples": 60, "gone_samples": gone,
            "cpu_avg_core_pct": 1.0, "cpu_max_core_pct": 3.0, "verdict": "PASS", "notes": [],
            "metrics": [{"metric": m, "n": 60, "verdict": v, "reason": "r", "head_median": 1,
                         "tail_median": 2, "growth_abs": 1, "growth_rel": 1.0,
                         "slope_per_hour": 10.0, "r2": 0.9} for m, v in verdicts.items()]}


def test_converted_document_passes_contract_with_local_test():
    doc = convert(_analysis([_target("name:audioserver",
                                     {"rss_kb": "SUSPECT_LEAK", "fds": "PASS", "threads": "WATCH",
                                      "swap_kb": "INSUFFICIENT_DATA"})]))
    run = validate_run(doc, allowed_source_types={SourceType.LOCAL_TEST})
    by = {c.case_id: c for c in run.cases}
    assert by["name:audioserver::rss_kb"].status is CaseStatus.FAILED
    assert by["name:audioserver::fds"].status is CaseStatus.PASSED
    assert by["name:audioserver::threads"].score == 0.5
    assert by["name:audioserver::swap_kb"].status is CaseStatus.SKIPPED
    assert by["name:audioserver::lifecycle"].status is CaseStatus.PASSED
    assert run.metadata.data_classification.value == "internal"


def test_default_contract_still_rejects_device_data():
    doc = convert(_analysis([_target("pid:1", {"rss_kb": "PASS"})]))
    with pytest.raises(ContractViolation):
        validate_run(doc)  # 默认只允许 synthetic：真实设备数据必须显式放行


def test_serial_number_not_leaked():
    doc = convert(_analysis([_target("pid:1", {"rss_kb": "PASS"})]))
    assert "SERIAL123" not in json.dumps(doc)
    assert doc["metadata"]["backend_id"] == "devmon-adb"


def test_converts_legacy_infinite_relative_growth():
    target = _target("pid:1", {"fds": "SUSPECT_LEAK"})
    target["metrics"][0]["growth_rel"] = float("inf")
    doc = convert(_analysis([target]))
    json.dumps(doc, allow_nan=False)
    run = validate_run(doc, allowed_source_types={SourceType.LOCAL_TEST})
    assert run.cases[0].status is CaseStatus.FAILED


def test_restart_and_missing_process_fail_lifecycle():
    doc = convert(_analysis([_target("name:svc", {"rss_kb": "PASS"}, pids=("10", "11"), gone=2),
                             _target("name:never", {}, pids=())]))
    run = validate_run(doc, allowed_source_types={SourceType.LOCAL_TEST})
    by = {c.case_id: c for c in run.cases}
    assert by["name:svc::lifecycle"].status is CaseStatus.FAILED
    assert by["name:never::lifecycle"].status is CaseStatus.ERROR


def test_rejects_non_devmon_input():
    with pytest.raises(ValueError):
        convert({"tool": "other"})


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="需要 Linux /proc")
def test_end_to_end_sample_then_convert(tmp_path):
    leak = subprocess.Popen([sys.executable, os.path.join(HERE, "leaker.py"), "leak"])
    try:
        time.sleep(0.5)
        out = tmp_path / "run"
        assert D.main(["sample", "--local", "--pid", str(leak.pid), "--interval", "0.5",
                       "--duration", "8", "--out", str(out), "--quiet"]) == 0
        assert main([str(out / "analysis.json"), "--dataset-id", "leaker", "--run-id", "e2e-1"]) == 0
        doc = json.loads((out / "aiqe-result.json").read_text(encoding="utf-8"))
        run = validate_run(doc, allowed_source_types={SourceType.LOCAL_TEST})
        assert run.run_id == "e2e-1"
        assert any(c.status is CaseStatus.FAILED for c in run.cases)
    finally:
        leak.kill()
