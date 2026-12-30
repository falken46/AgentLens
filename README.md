# AgentLens

[![离线检查](https://github.com/falken46/AgentLens/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/falken46/AgentLens/actions/workflows/ci.yml)　[离线演示](#离线演示) · [架构](#核验与重评) · [实验结果](#实验结果) · [跨仓复算](guides/usage.md#跨仓复算) · [使用指南](guides/usage.md)

AgentLens 核对数据分析 Agent 报告里的数字和计算口径，定位出错的步骤，再用相同证据比较两版判定策略。

**数字碰巧算对，怎样发现 SQL 写错了？** 在 [42 个受控错例](EVALUATION_REPORT.md)上，只对比数字检出 **0/42**。改变两类输入后，检出 **42/42**，12 条合法查询均未误报。

## 离线演示

> 下单量从 10 单降至 9 单，环比下降 10%。

算术成立，问题在“单”字。[样本 T01 和 T02](examples/reports.json)里两周各有 **8 张订单**，支付明细分别有 **10 笔和 9 笔**。同一组数字用来描述支付笔数可以放行，用来描述订单量就要拦截。

在仓库根目录运行。需要 [uv](https://docs.astral.sh/uv/) 和 Python 3.11 或更高版本，默认使用 3.12。首次安装可能联网。**安装后可离线运行，无需模型密钥。**

```sh
uv sync --locked
uv run --locked agentlens verify examples/reports.json
uv run --locked agentlens demo
```

`verify` 对 12 份结构化报告给出 3 份放行、5 份拦截和 4 份待复核。以下节选展示了三种判定。

```text
T01      BLOCK
    numbers.pct VIOL observed=-10 expected=0.00
    numbers.method VIOL observed=count_payment_id expected=count_order_id step=2
T02      PASS
T03      REVIEW
    numbers.prior UNKNOWN observed=8 expected=? missing_or_undefined_value
```

| 样本 | 判断依据 | 下一步 |
| --- | --- | --- |
| T01 · 下单量 | 第 2 步误数支付记录，实际订单量环比为 0%。 | 按订单 ID 去重计数，重算并修改报告。 |
| T02 · 支付笔数 | 10 笔变成 9 笔，环比确实下降 10%。 | 放行该项结论。 |
| T03 · 缺少上期数据 | 缺少基期，无法核实环比。 | 补齐快照后再核验。 |

## 核验与重评

![结构化报告经过证据检查和策略判定，保存为批次，复用检查结果重评后比较版本](assets/architecture.svg)

`verify` 读取已经拆分的主张和快照。`rejudge` 复用检查结果，`diff` 对比两批判定。[按步骤重评同一批报告](guides/usage.md#对同一批证据重评) · [核验入口](src/agentlens/service.py)

`demo` 还会单独运行 [SQL 变异实验](src/agentlens/evaluation/mutation_ablation.py)。在 SQLite 副本里新增一张未支付订单，支付笔数应当不变。订单左连接支付明细后，`COUNT(*)` 会多算一行，`COUNT(payment_id)` 则不会。这让原数据上恰好得到正确数字的错误查询暴露出来。

## 实验结果

| 对照 | 关键结果 | 如何解读 |
| --- | --- | --- |
| [SQL 语义检查](src/agentlens/evaluation/mutation_ablation.py) | 只对比数字检出 **0/42**，追加一笔支付后 **6/42**，再加入未支付订单后 **42/42**。 | 三种策略在 12 条合法 SQL 上均无误报。样本限于本次构造的订单和支付场景。 |
| [业务报告核验](src/agentlens/evaluation/business_benchmark.py) | 留出报告上，纯规则 **12/12**，直接模型 **9/12**，混合方案 **8/12**，修复后复测 **12/12**。 | 仅 4 道留出题。首轮混合有 3 份解析失败，修复后的复测与纯规则持平。 |
| [AgentRx 根因定位](src/agentlens/evaluation/agentrx_scorer.py) | 加入违规日志后，根因步骤严格命中从 **10/38** 降至 **9/38**。 | Microsoft AgentRx 的 Magentic-One 留出集，`deepseek-chat` 单轮配对，未观察到改善。 |

[评测报告](EVALUATION_REPORT.md)列出实验设计、失败案例和分母。业务评测共 10 题、30 份报告，主要采用受控错误和单人标注。

## 复算 Fin 导出的财报

[跨仓演示](guides/usage.md#跨仓复算)从 [Fin Research Agent](https://github.com/falken46/fin-research-agent) 的合成财报包读取两期营收。营收从 80 万元升至 100 万元，脚本从原值算出 **25.00%**，指出 **20.00%** 与证据不符。此入口仅核对指定数值。

[开发与验收](guides/usage.md#开发与验收) · [数据边界](data/README.md) · [实验登记](experiments/README.md)
