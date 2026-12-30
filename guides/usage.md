# 从核验一份周报到比较两版规则

[返回首页](../README.md) · [合成输入](../examples/reports.json) · [跨仓复算](#跨仓复算) · [评测报告](../EVALUATION_REPORT.md)

在仓库根目录运行。项目支持 Python 3.11 及以上，默认版本为 3.12。使用 [uv](https://docs.astral.sh/uv/) 执行 `uv sync --locked`。安装好依赖后，本页的核验、重评和比较命令都可以离线运行，不读取模型凭据。

## 先找到证据

```bash
uv run --locked agentlens verify examples/reports.json --json
```

在输出的 `records` 中找到 `sample_id` 为 `T01` 的记录，沿下面三处核对。

1. `verdict` 中的 `decision` 是整份报告的判定，`claims` 列出每个主张的判定。T01 的 `numbers` 被拦截。
2. `findings` 中 `check_id=current` 的 `observed` 是报告值 `9`，`expected` 是复算值 `8`。`evidence_ids` 指向 `snapshot/prior` 和 `snapshot/current`。再看 `check_id=method`，第 2 步用支付笔数计算订单数。这里的步骤号来自输入映射。
3. `check_manifest` 列出本应执行的检查和规则版本，`coverage` 标明原文哪些区间已覆盖。删除一项必检结果或漏掉非空白原文会产生 `UNKNOWN`，可用[防漏检测试](../tests/test_anti_omission.py)核对。

[当前策略](../src/agentlens/policy.py)聚合仍生效的检查项。发现已确认的冲突 `VIOL` 就拦截。证据不足、必检项缺失或某项主张只有跳过记录时转复核。只有证据支持全部主张且没有阻断项或未决项时才放行。

## 对同一批证据重评

以下 PowerShell 命令每次生成新目录。先按当前策略核验，再模拟“缺项优先”，最后从模拟策略向当前策略比较。

```powershell
$batch = "runs/demo-" + [guid]::NewGuid().ToString("N")
uv run --locked agentlens verify examples/reports.json --out "$batch/current"
uv run --locked agentlens rejudge "$batch/current" --simulate-missing-first --out "$batch/simulated"
uv run --locked agentlens diff "$batch/simulated" "$batch/current"
```

终端摘要应为 `changed=3  unchanged=9  incomparable=0  llm_calls=0`。发生变化的是 E1、E2、E5。以 E2 为例，上期缺数据，本期报告写 9，快照只有 8。“缺项优先”把它转给人工，当前策略优先处理已确认的数字错误，判定从 `REVIEW` 变为 `BLOCK`。

模拟开关只用于比较优先级。去掉 `--simulate-missing-first` 就是用当前策略重评旧批次。`changed` 表示判定或检查结果发生变化。要判断新策略是否更好，还需独立的参考标签。

| 命令 | 读取与产出 |
| --- | --- |
| `demo` | 运行内存数据库、SQL 反例、受控回放、财报复算和策略对照。中间批次放在临时目录 |
| `verify INPUT` | 读结构化 JSON 数组，成功后新建核验批次 |
| `rejudge RUN` | 校验已保存的证据，用原检查结果、必检清单和覆盖记录产生新批次，保留父运行编号 |
| `diff BEFORE AFTER` | 按样本、主张、检查项对齐，输出差异。样本缺失，或输入、快照摘要不一致时记为不可比 |

四个命令均支持 `--json`。`verify` 和 `rejudge` 默认输出到 `runs/<run_id>`，也可用 `--out` 指向新目录。两者拒绝覆盖既有目录。输入校验以批次为单位，失败时不发布部分结果。`PASS`、`REVIEW`、`BLOCK` 都是有效的业务结果，进程退出码均为 0。参数错误、产物损坏或写入失败返回 2。

新批次有五个文件。`manifest.json` 记录版本、输入摘要和各文件校验值。`check_manifest.json`、`coverage.json`、`findings.json`、`verdict.json` 记录必检项、原文覆盖、证据和判定。请另外保管对应的输入与快照。重评不会重新查询数据库。改了 SQL、指标计算方法或输入后，需要重新核验。

在 Bash 中可用下面的等价命令。输出目录由 `mktemp` 创建，核验和重评各用其中一个新子目录。

```bash
mkdir -p runs
batch=$(mktemp -d runs/demo.XXXXXXXX)
uv run --locked agentlens verify examples/reports.json --out "$batch/current"
uv run --locked agentlens rejudge "$batch/current" --simulate-missing-first --out "$batch/simulated"
uv run --locked agentlens diff "$batch/simulated" "$batch/current"
```

## 接入自己的结构化报告

例如，T01 和 T02 使用下列同一份订单快照。每个元素表示一张订单的支付笔数。计算订单数看长度，计算支付笔数看总和。

```json
{
  "prior": [1, 2, 1, 2, 1, 1, 1, 1],
  "current": [1, 1, 1, 2, 1, 1, 1, 1]
}
```

复制[样例文件](../examples/reports.json)到本地，替换原文、主张和快照。调用方负责提供正确的文本切分、数值、方法与步骤映射。命令行不会自动从任意自由文本抽取全部主张。

- 批次内 `sample_id` 唯一，报告内 `claim_id` 唯一。`span` 按 Python 字符下标从 0 开始，左闭右开，原文切片要与 `text` 一致。
- `reported`、`revenue`、`roe` 采用十进制字符串。未知值填 `null`。已知指标应填全字段。财务增额按亿元，增长率按百分数，ROE 变化按百分点。
- `prior` 与 `current` 分别表示两周各订单对应的支付笔数。`[0, 1, 2]` 有 3 张订单、3 笔支付和 2 张有支付记录的订单。`[]` 表示确认没有订单，`null` 表示证据缺失。存在支付记录不能证明支付成功。
- 建议单独拆成 `advice` 主张。建议缺少可核实依据时转复核。未知指标或方法记为 `UNKNOWN`，已有明确冲突仍会拦截。

## SQL 与受控回放

`uv run --locked agentlens demo` 在合成数据上执行[只读 SQL 检查](../src/agentlens/checks/sql_sandbox.py)，并在隔离副本里[改变输入](../src/agentlens/checks/mutations.py)。M-A 为已有支付记录的订单再加一笔支付，M-B 新增没有支付记录的订单，M-C 给原本没有支付记录的订单增加第一笔支付。不同指标在这些操作下应有不同变化。

受控回放 T06a–T06d 保持原记录不变。只改 SQL 但保留错误文案，结果仍为 `BLOCK`。同步重算数字，投放建议仍缺依据，结果变为 `REVIEW`。补齐且核验建议依据后才变为 `PASS`。这些是演示中的独立变体，与 JSON 批次里的单条 T06 分开解读。

## 跨仓复算

**80 万元增至 100 万元，增幅是 25% 还是 20%？** 这两个结果分别以上期和本期为分母。同比增长率使用上期营收，因此 `(100 − 80) / 80 = 25%`。

把本仓库和 [Fin Research Agent](https://github.com/falken46/fin-research-agent) 放在同一父目录，保留目录名 `fin-research-agent` 和 `AgentLens`。以下命令从 `AgentLens` 根目录开始，每个仓库各自使用锁定的 Python 环境。只需在任一项目的指南里执行一次。

```sh
cd ../fin-research-agent
uv run --locked python -m scripts.bundle_demo
cd ../AgentLens
uv run --locked python examples/check_fin_growth.py ../fin-research-agent/runtime/demo/fin-bundle
```

[导出演示](https://github.com/falken46/fin-research-agent/blob/main/scripts/bundle_demo.py)独立构造 7 个合成事件，包含一次模拟的财报工具返回。导出器按白名单提取两行营收，企业代号替换为 `e1`。这里不调用生产查询工具，也不读取默认回放文件。工具参数、问题与回答正文均未写入示例包。

[核验脚本](../examples/check_fin_growth.py)先校验包的文件清单与摘要，再按年度读取金额，调用财务指标实现重新计算。预期输出如下。

```text
营收（元） 2017=800,000.00  2018=1,000,000.00
复算增幅 25.00%
一致    25.00%
不一致  20.00%
```

- **重看结果**　保留生成目录，在 `AgentLens` 里重跑最后一条命令。要重新导出，在 Fin 命令后加 `--output runtime/demo/fin-bundle-2`，并同步替换读取路径。生成器拒绝覆盖已有目录。
- **区分两种结果**　示例完成两次对照时退出码为 0，其中一项故意不一致。文件校验失败、两期营收不完整或上期营收为零时返回 2，不能据此推断增长率为零。
- **使用范围**　此示例固定企业代号、日期和两个待核数值，不做全文评分。保管好自己的真实数据包，文件校验只能检查与清单的一致性。

## 离线核验 Fin 任务

对有权查看的轨迹，按[导入说明](../src/agentlens/adapters/FIN_BUNDLE.md)在本地生成并读取轨迹包。包中可能含原文、财报原值和工具返回，请存放在私有目录。只把本次检查需要的字段交给下游模块。

- [年报筛选](../src/agentlens/checks/fin_screen.md)与[查询证据](../src/agentlens/checks/fin_lineage.md)核对选年、原值和先后关系。显示值相同仍要按未舍入原值比较。
- [收尾预算](../src/agentlens/diagnosis/fin_closing.md)按请求发出前的状态检查余额。[服务回执](../src/agentlens/diagnosis/fin_response.md)和[独立结算](../src/agentlens/diagnosis/fin_settlement.md)分别核对，应用层回执不能证明实际扣款。
- [版本回归](../src/agentlens/evaluation/FIN_REGRESSION.md)用匿名位置对齐两个开发版本，提供可运行的合成示例。新增证据与更换实现应分别比较。

## 开发与验收

```bash
uv run --locked pytest -q
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked mypy
uv build --wheel
```

从 [service.verify](../src/agentlens/service.py) 阅读核验流程。新增指标时，先在 [tests](../tests) 写正常、错误、缺证、删项和不变量用例，再添加 `MetricSpec`、计算函数并在[指标表](../src/agentlens/metrics/registry.py)注册。修改口径时更新指标版本。修改判定优先级时更新 `POLICY_VERSION`，按上文步骤重评冻结批次。

| 关注点 | 代码入口 |
| --- | --- |
| 数据契约、原文跨度与证据 | [contracts](../src/agentlens/contracts.py) · [adapters](../src/agentlens/adapters) · [claims](../src/agentlens/claims) |
| 订单、支付及财报重算 | [metrics](../src/agentlens/metrics) · [checks](../src/agentlens/checks) |
| 轨迹归因、违规日志与配对评分 | [diagnosis](../src/agentlens/diagnosis) · [evaluation](../src/agentlens/evaluation) |
| 判定策略、批次保存与人工复核 | [policy](../src/agentlens/policy.py) · [storage](../src/agentlens/storage.py) · [persistence](../src/agentlens/persistence.py) |
| 模型调用、预算限制与 LangGraph 进程恢复 | [llm](../src/agentlens/llm) · [workflow](../src/agentlens/workflow) · [恢复测试](../tests/test_workflow_recovery.py) |

领域层隔离由[架构测试](../tests/test_anti_leakage.py)约束。核验时只使用可见输入，独立标签留在评分阶段。Microsoft AgentRx 的 Magentic-One 归因数据、Jaffle Shop 数据快照与本仓合成示例用途不同。外部数据按原项目许可获取和使用，数据边界见 [data](../data/README.md)。在线实验还需准备相应数据和服务配置，可能产生费用。具体方法见[评测报告](../EVALUATION_REPORT.md)和[实验登记](../experiments/README.md)。
