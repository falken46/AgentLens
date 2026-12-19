# 实验登记与产物目录

本目录保存本地运行产生的原始 JSONL 预测、违规日志与成本账单（默认由 `.gitignore` 忽略，不提交大体积原始日志）。

对外公开的完整实测汇总与 Bad Case 分析见根目录 [EVALUATION_REPORT.md](../EVALUATION_REPORT.md)。

本地实验目录按批次与评测切分组织：

- `exp00_debug_smoke/`：3 条自制短轨迹在线连通性冒烟。
- `exp01_pilot/` 与 `exp01_holdout_r1/`：AgentRx（EMNLP 2026）Magentic-One `pilot-6` 试跑与 `holdout-38` 第 1 轮盲测配对产物。
- `exp02_business_r_holdout/`（v1 首跑基线）、`exp02_business_v2_dev/` 与 `exp02_business_v2_holdout/`：业务 10 题 / 30 报告 `R` vs `L` vs `H` 对照产物。
