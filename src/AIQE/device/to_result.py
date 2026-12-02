"""把 devmon 的 analysis.json 转换为 AIQE 结果契约文档（aiqe.result/0.1.0）。

映射规则（每个"目标 × 指标"是一个用例）：

    case_id   = "<target>::<metric>"       例如 "name:audioserver::rss_kb"
    category  = "device_stability"
    judge     = PASS → score 1.0 / passed True
                WATCH → score 0.5 / passed False
                SUSPECT_LEAK → score 0.0 / passed False
                INSUFFICIENT_DATA → score None / passed None（契约状态为 SKIPPED）

另外每个目标再生成一个 "<target>::lifecycle" 用例：进程在测试期间重启过或消失过，
就判为不通过。这样一来，PROCESS_RESTARTED 不会因为每个指标单看都正常而被淹没。

来源声明固定为：
    source_type         = "local_test"（真实设备或本机运行，不是合成数据）
    data_classification = "internal"（设备数据默认不提交进 Git）

AIQE 的契约默认只接受 synthetic。读取转换结果时需要显式允许 local_test：

    validate_run(doc, allowed_source_types={SourceType.LOCAL_TEST})

用法：

    python3 -m AIQE.device.to_result runs/audio-1h/analysis.json --out runs/audio-1h/aiqe-result.json
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from AIQE.contract import SCHEMA_VERSION

CONVERTER_ID = "aiqe.device.devmon"
CONVERTER_VERSION = "0.1.0"
CATEGORY = "device_stability"

_SCORE = {
    "PASS": (1.0, True),
    "WATCH": (0.5, False),
    "SUSPECT_LEAK": (0.0, False),
    "INSUFFICIENT_DATA": (None, None),
}


def _metric_case(target: str, m: dict[str, Any]) -> dict[str, Any]:
    score, passed = _SCORE.get(m.get("verdict", ""), (None, None))
    growth_rel = m.get("growth_rel")
    if isinstance(growth_rel, float) and not math.isfinite(growth_rel):
        growth_rel = None
    return {
        "case_id": f"{target}::{m['metric']}",
        "category": CATEGORY,
        "execution": {"error": None, "backend": "devmon"},
        "judge": {
            "score": score,
            "passed": passed,
            "reasons": [f"{m.get('verdict')}: {m.get('reason', '')}"],
            "metrics": {
                "points": m.get("n"),
                "head_median": m.get("head_median"),
                "tail_median": m.get("tail_median"),
                "growth_abs": m.get("growth_abs"),
                "growth_rel": growth_rel,
                "slope_per_hour": m.get("slope_per_hour"),
                "r2": m.get("r2"),
            },
        },
    }


def _lifecycle_case(t: dict[str, Any]) -> dict[str, Any]:
    pids = t.get("pids") or []
    gone = int(t.get("gone_samples") or 0)
    if not pids:
        return {
            "case_id": f"{t['target']}::lifecycle",
            "category": CATEGORY,
            "execution": {"error": "target process never observed", "backend": "devmon"},
        }
    restarted = len(pids) > 1
    passed = not restarted and gone == 0
    reasons = []
    if restarted:
        reasons.append(f"process restarted {len(pids) - 1} time(s)")
    if gone:
        reasons.append(f"{gone} sample(s) with process absent")
    return {
        "case_id": f"{t['target']}::lifecycle",
        "category": CATEGORY,
        "execution": {"error": None, "backend": "devmon"},
        "judge": {
            "score": 1.0 if passed else 0.0,
            "passed": passed,
            "reasons": reasons or ["process alive for the whole run"],
            "metrics": {"pid_count": len(pids), "gone_samples": gone,
                        "cpu_avg_core_pct": t.get("cpu_avg_core_pct"),
                        "cpu_max_core_pct": t.get("cpu_max_core_pct")},
        },
    }


def _created_at(analysis: dict[str, Any]) -> str:
    meta = analysis.get("meta") or {}
    raw = meta.get("finished_at") or meta.get("started_at") or analysis.get("generated_at")
    if raw:
        try:
            return datetime.fromisoformat(raw).astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    return datetime.now(timezone.utc).isoformat()


def convert(analysis: dict[str, Any], *, run_id: str | None = None,
            dataset_id: str = "devmon-targets", dataset_version: str = "1") -> dict[str, Any]:
    """devmon analysis.json（dict）→ aiqe.result/0.1.0 文档（dict）。

    run_id 默认由开始时间生成。dataset_id / dataset_version 用来标识"同一组被测进程和场景"，
    只有它们相同，两次运行之间才可以做回归对比，例如 "audio-open-close" / "500x"。
    """
    if analysis.get("tool") != "devmon":
        raise ValueError("not a devmon analysis.json (missing tool=devmon)")
    meta = analysis.get("meta") or {}
    created = _created_at(analysis)
    rid = run_id or "devmon-" + created.replace(":", "").replace("-", "")[:15]
    cases: list[dict[str, Any]] = []
    for t in analysis.get("targets", []):
        for m in t.get("metrics", []):
            cases.append(_metric_case(t["target"], m))
        cases.append(_lifecycle_case(t))
    runner = str(meta.get("runner", "unknown"))
    # 只保留通道类型（adb / local），不写设备序列号
    backend = runner.split(":", 1)[0]
    if backend not in {"adb", "local"}:
        backend = "unknown"
    return {
        "schema_version": SCHEMA_VERSION,
        "test_plan_id": "device-stability",
        "metadata": {
            "run_id": rid,
            "created_at": created,
            "dataset_id": dataset_id,
            "dataset_version": dataset_version,
            "judge_id": CONVERTER_ID,
            "judge_version": f"{CONVERTER_VERSION}+devmon-{analysis.get('version', '?')}",
            "model_id": "device-under-test",
            "backend_id": f"devmon-{backend}",
            "source_type": "local_test",
            "data_classification": "internal",
            "notes": f"overall={analysis.get('overall')}; interval_s={meta.get('interval_s')}; "
                     f"samples={meta.get('samples')}",
        },
        "cases": cases,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aiqe-devmon-to-result",
                                 description="devmon analysis.json → aiqe.result/0.1.0")
    ap.add_argument("analysis")
    ap.add_argument("--out", help="输出路径，默认与输入同目录的 aiqe-result.json")
    ap.add_argument("--run-id")
    ap.add_argument("--dataset-id", default="devmon-targets")
    ap.add_argument("--dataset-version", default="1")
    args = ap.parse_args(argv)
    src = Path(args.analysis)
    doc = convert(json.loads(src.read_text(encoding="utf-8")), run_id=args.run_id,
                  dataset_id=args.dataset_id, dataset_version=args.dataset_version)
    out = Path(args.out) if args.out else src.with_name("aiqe-result.json")
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
