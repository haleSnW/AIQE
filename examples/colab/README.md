# AIQE on Colab：模型升级前的质量门禁

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/haleSnW/AIQE/blob/master/examples/colab/aiqe_colab_quickstart.ipynb)

点开徽章 → 菜单「代码执行程序 → 更改运行时类型 → T4 GPU」→「全部运行」。免费 T4 即可，DEMO 约 10 分钟。

## 它演示什么

业务团队想把助手模型从 `Qwen2.5-0.5B-Instruct` 升级到 `Qwen2.5-1.5B-Instruct`。上线前用 AIQE 对两个版本跑同一套用例：

| 步骤 | 用到的 AIQE 组件 | 说明 |
|---|---|---|
| A. 30 秒 Quickstart | `MockEvalBackend` → `ExecutionRunner` → `OutputJudge` → `RegressionAnalyzer` → `EvaluationReport`；`AIQE.synthetic` + `AIQE.dashboard` | CPU 即可，不下载模型 |
| B. 接入真实模型 | `AIQE.protocol.Backend` 协议 | notebook 内约 80 行的 Hugging Face transformers 后端，写法同 [`ollama_backend.py`](../ollama_backend.py) |
| C. LLM-as-judge | （示例代码，不属于 AIQE 包） | `Qwen2.5-7B-Instruct` 4-bit，按 correctness / instruction_following / completeness / safety 打 1–5 分 |
| D. 回归与分歧 | `RegressionAnalyzer`、`classify_delta` | 确定性评分和 LLM 裁判各自判回归，并列出两者结论不一致的用例 |
| E. 报告 | `EvaluationReport` | `REPORT.md`、`summary.json`、两份报告 JSON 与 `SHA256SUMS` |

把 `B1` 的用例换成你的业务用例、把 `B2` 的模型换成你的模型，流程不用改。

## 两种规模

| PROFILE | 用例 | 免费 T4 用时（参考） |
|---|---|---|
| `DEMO`（默认） | 4 个标准用例 | ~10 分钟（其中 7B 裁判下载 + 量化约 5 分钟） |
| `FULL` | 18 个内置用例 + 30 个手写合成用例（[`cases_synthetic.json`](cases_synthetic.json)） | 见下方示例报告 |

没有 GPU 时 notebook 自动改用 mock 后端和占位裁判，整条流水线照样跑完，便于先看结构；此时分数不代表任何模型的质量。

## 设计约束

- **只用 AIQE 的公开 API**，安装固定到公开仓库的一个提交（`AIQE_REF`）。
- **可复现**：贪心解码；每个模型加载前从 Hugging Face 读取许可证和 revision SHA，许可证不在 Apache-2.0 / MIT 白名单内就停止，不下载权重；revision 写进 `summary.json`。
- **数据**：全部是公开或手写合成用例，人名、订单号、事故经过均为虚构；不需要任何 API key。
- **LLM 裁判是实验性示例，不是权威评分**：与被测模型同属 Qwen 家族，可能偏向自家风格；输出解析失败的条目标记为 `parse_error`，不补分。用它找出需要人工复核的用例。
- **AIQE 的既有回归语义**：只有分数提升才算 `pass`，持平（delta = 0）也记为 `degraded`。报告里单独给出持平条数，避免误读。
- **速度数据只代表 Colab T4 + transformers**，不能外推到其他硬件或推理框架（例如 Apple Silicon 上的 MLX）。

## 示例报告

`FULL` 规模在 Colab T4 上的一次实跑结果见 [示例报告](../../docs/demo/colab/REPORT.md)，附 `summary.json` 和 `SHA256SUMS`。逐用例原始回答保存在运行者的本地下载中。

## 维护

notebook 由 [`build_notebook.py`](build_notebook.py) 生成，合成用例从 `cases_synthetic.json` 嵌入，保证 notebook 自包含：

```bash
pip install nbformat
python examples/colab/build_notebook.py          # 重新生成
python examples/colab/build_notebook.py --check  # CI 用：notebook 与生成器不一致时失败
```

CI 会在 CPU 上以 mock 模式完整执行一遍 notebook（FULL 用例集），保证代码路径不腐化。

无界面执行时可以用环境变量覆盖表单值：`AIQE_NB_PROFILE`、`AIQE_NB_BACKEND_MODE`、`AIQE_NB_LLM_JUDGE`、`AIQE_NB_TIME_BUDGET_MIN`、`AIQE_NB_OUT`、`AIQE_NB_DOWNLOAD`、`AIQE_SKIP_INSTALL`、`AIQE_PIP_SPEC`。
