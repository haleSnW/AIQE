"""AIQE.device —— 设备侧稳定性测试。

devmon：通过 adb 或本机 /proc 采样 Android / Linux 进程的 CPU、RSS、Swap、线程、FD（可选 PSS），
做泄漏趋势判定；to_result：把判定结果转换为 aiqe.result/0.1.0，复用 AIQE 的契约与回归对比。

两个模块都只依赖标准库。
"""
