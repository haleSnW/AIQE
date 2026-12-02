# AIQE.device.devmon —— 设备侧资源泄漏监测

[English summary](#english-summary)

devmon 在压测或长稳测试期间，定时采样 Android / Linux 进程的 **CPU、RSS、Swap、线程数、FD 数**（可选 PSS），
用可以复核的规则判定是否疑似泄漏，并输出 CSV、Markdown、HTML 和 JSON。它只用 Python 标准库，被测设备上不需要安装任何东西。

它负责**发现**：哪个进程、哪个指标、增长得多快。**定位**到具体代码，交给 Perfetto / heapprofd、`dumpsys meminfo`、`/proc/<pid>/smaps` 这类工具。

## 快速开始

```bash
pip install -e .                      # 或者直接用 python3 -m AIQE.device.devmon

out=$(mktemp -d)
aiqe-devmon list --adb --top 20       # 找到被测进程
aiqe-devmon sample --adb --name audioserver --interval 5 --duration 3600 \
    --pss-every 12 --out "$out"        # 采样，结束后自动分析
aiqe-devmon analyze "$out/samples.csv" --threshold rss_kb:0.03:4096   # 换阈值重新分析
aiqe-devmon-to-result "$out/analysis.json" --dataset-id audio-open-close  # 转成 AIQE 结果文档
```

Linux 开发板或本机进程，把 `--adb` 换成 `--local`。多台设备时加 `--serial <序列号>`。读取其他进程的 FD 需要 root（userdebug 版本先执行 `adb root`）。

## 判定规则

先丢掉前 10% 的点作为预热，再对每个指标计算：后 1/4 中位数和前 1/4 中位数之差（绝对增长和相对增长），以及线性回归的斜率和 R²。

| 结论 | 条件 |
|---|---|
| `SUSPECT_LEAK` | 相对增长 ≥ rel，**并且**绝对增长 ≥ abs，**并且**斜率 > 0 且 R² ≥ r2 |
| `WATCH` | 增长达到阈值，但不是线性的（阶梯式、周期性，或一次性分配） |
| `PROCESS_RESTARTED` | 测试期间 PID 变了；趋势只按最长的那一段计算 |
| `PASS` / `INSUFFICIENT_DATA` | 没达到阈值 / 有效点太少 |

默认阈值：RSS、PSS 为 +5% 且 +2 MB；FD 为 +10% 且 +8 个；线程为 +20% 且 +4 个；Swap 为 +20% 且 +4 MB；R² 都是 0.6。
用 `--threshold metric:rel:abs[:r2]` 覆盖。建议先在一个已知正常的版本上跑 3 次，把阈值定在观测到的最大增长的 1.5–2 倍。

## 输出

| 文件 | 内容 |
|---|---|
| `samples.csv` | 每个采样点、每个目标一行：时间、PID、状态、CPU%（占总 CPU，以及折算成单核）、RSS/Swap/PSS（KB）、线程数、FD 数、系统可用内存 |
| `events.jsonl` | not_found / appeared / gone / restart / multiple_pids / sample_error / pss_error |
| `REPORT.md`、`report.html` | 结论表和每个指标的曲线（HTML 里带趋势线） |
| `analysis.json` | 机器可读的结论，`aiqe-devmon-to-result` 的输入 |

`--fail-on-suspect` 会在出现 `SUSPECT_LEAK` 时返回退出码 2，可以直接用作 CI 门禁。

## 和 AIQE 结果契约的关系

`AIQE.device.to_result` 把每个"目标 × 指标"转成一个用例：PASS 记 1.0，WATCH 记 0.5，SUSPECT 记 0.0，数据不足时不评分。另外每个目标还有一个 `lifecycle` 用例，进程重启或消失就判失败。

转换结果声明 `source_type=local_test`、`data_classification=internal`。AIQE 契约**默认只接受 synthetic**，读取设备数据时需要显式放行：

```python
from AIQE.contract import SourceType, validate_run
run = validate_run(doc, allowed_source_types={SourceType.LOCAL_TEST})
```

真实设备数据属于 internal。请将采样输出保存在 Git 工作树之外。报告可能含进程名称、PID 和本地路径，采样元数据仅记录采集通道类型。仓库里的测试只使用合成的被测进程（`tests/device/leaker.py`）。

## 局限

- RSS 包含共享库和文件映射，Java 进程还会随 GC 起伏。Android 上判断内存，以 PSS 和 `dumpsys meminfo` 的分项为准。
- macOS 没有 `/proc`，不支持 `--local`，只能通过 `--adb` 采集设备。QNX 不支持。
- 默认阈值是经验起始值，需要针对你自己的设备和场景校准。

## English summary

`AIQE.device.devmon` samples CPU, RSS, swap, threads and open FDs (optionally PSS via `dumpsys meminfo`) of Android or Linux processes over `adb shell` or local `/proc`. It needs nothing installed on the device under test. It tracks restarts by process name and flags suspected leaks by requiring a relative growth, an absolute growth and a linear trend (slope > 0, R² ≥ threshold) after a warm-up cut. It writes CSV, events, Markdown, a single-file HTML report and JSON; `--fail-on-suspect` exits 2 for CI gating. `AIQE.device.to_result` converts the verdicts into `aiqe.result/0.1.0` documents with `source_type=local_test` and `data_classification=internal`. The contract still accepts only `synthetic` by default, so device data must be allowed explicitly. Do not commit real device data.
