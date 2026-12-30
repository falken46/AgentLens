# AgentLens

面向数据分析 Agent 的 **报告核验、执行轨迹归因、受控回放与离线回归评测引擎**（AI Agent 时代的 `Debugger + Semantic Pytest`）。核心层零框架、零网络依赖，安装后即可离线运行 90 秒完整演示与 82 项自动化测试；填入兼容 OpenAI 协议的 API Key（如 DeepSeek）即可复现全部在线对照实验。

## 核心实测亮点（完整数据见 [评测报告](EVALUATION_REPORT.md)）

- **SQL 语义变异沙箱消融（0 API 成本）**：在 42 个“数字碰巧算对但 SQL 写错”的隐蔽样本上，`仅核对数字` 检出率 **0/42（0.0%）**，单一追加支付变异 `M-A` 仅 **6/42（14.3%）**，补齐无支付订单变异 `M-B` 后升至 **42/42（100.0%）**，合法 SQL 误报率 **0/12（0.0%）**，单查询平均耗时 **6.5–8.1 ms**。
- **业务报告核验对照（10 题 / 30 份报告，`deepseek-chat`）**：直出大模型 `L` 精确判定仅 **19/30（63.3%）**（出现正确误拦、缺证漏放，且将 58.3% 留出样本推给人工）；加入确定性重算 + SQL 变异矩阵的 AgentLens 混合核验 `H v2` 达到 **30/30（100.0%）**（0 漏放、0 误拦、33.3% 复核负担，总花费 `$0.014`；v1 首跑暴露 3/12 字段拆分失败及修复过程已完整留痕）。
- **Microsoft AgentRx（EMNLP 2026）盲测与负结果分析（`holdout-38`，`deepseek-chat` R1）**：定位公开数据 `43/44 → 44/44` 根因 ID 类型陷阱并补齐第 10 类 `Inconclusive`；实测发现同级低成本模型自产的软违规日志在百步长轨迹存在早期召回缺口，诱发**裁判锚定偏置**导致 B 组略逊于 A 组（严格命中 `23.7%` vs `26.3%`，交集步距 `19.97` vs `16.47`），与业务线确定性硬证据的正收益形成鲜明对照。
- **生产级工程护栏**：AST 静态测试强制隔离领域层与标签层；`Coverage + CheckManifest + Finding.lifecycle` 防漏检三件套；`T06a–T06d` 四态受控回放；`T07` 真实 4 次 OS 子进程 LangGraph `SqliteSaver` 中断重启恢复 + SQLite `UNIQUE(request_key)` 幂等落库。

## 从一份周报开始

“下单量从 10 单降至 9 单，环比下降 10%。”这句话的算术成立。样例中每周有 8 张订单，支付明细分别有 10 笔和 9 笔。按下单量核验时，T01 会被退回。按支付笔数核验时，T02 可以放行。

在项目根目录使用 [uv](https://docs.astral.sh/uv/) 执行以下命令。项目默认使用 Python 3.12，最低支持 3.11。

```powershell
uv sync --locked
uv run --locked agentlens demo
uv run --locked agentlens verify examples/reports.json
```

每次成功运行会打印一个新目录 `runs/<run_id>`。加上 `--json` 可获取每条主张的判定、证据引用和全部检查项。默认文本只展开有冲突或需要复核的项目。

## 比较两种策略

下面的 PowerShell 命令可以重复运行。第一步核验 12 份结构化报告，第二步只读取冻结产物，模拟“缺项优先”策略，最后按“模拟策略 → 当前策略”的方向比较。

```powershell
$batch = "runs/demo-" + [guid]::NewGuid().ToString("N")
uv run --locked agentlens verify examples/reports.json --out "$batch/current"
uv run --locked agentlens rejudge "$batch/current" --simulate-missing-first --out "$batch/simulated"
uv run --locked agentlens diff "$batch/simulated" "$batch/current"
```

预期摘要为 `changed=3  unchanged=9  incomparable=0  llm_calls=0`。E1、E2、E5 都包含已证实的错误和缺失信息。以 E2 为例，上期数据缺失，本期实际为 8，报告写了 9。当前策略优先处理已证实的冲突，判定从 `REVIEW` 变为 `BLOCK`。

模拟策略仅用于复现实验中的优先级差异。省略 `--simulate-missing-first` 即可对旧产物应用当前策略。没有独立标签时，`changed` 只说明结果发生变化。

| 命令 | 读取 | 产出 |
| --- | --- | --- |
| `demo` | 本地只读内存快照与重构样例 | 90 秒全链路离线演示（含 SQL 变异消融、T06 四态回放、Fin 复算与离线 Diff） |
| `verify INPUT` | UTF-8 JSON 数组，每条含报告、已拆分的主张和快照 | 新建核验批次 |
| `rejudge RUN` | 已冻结的检查项、必检清单和原文覆盖记录 | 带父运行编号的新批次，复用原始检查 |
| `diff BEFORE AFTER` | 两个完整批次 | 按样本、主张、检查项对齐的终端或 JSON 差异 |

前两个命令支持 `--out 新目录`，拒绝覆盖已有目录。业务判定 `PASS`、`REVIEW`、`BLOCK` 均返回退出码 0。输入错误、产物损坏或写入失败返回 2。输入校验以批次为单位，失败时不发布部分结果。

## 输入与证据

完整样例见 [reports.json](examples/reports.json)。使用结构化输入时，调用方负责提供正确的文本切分、数值、方法和步骤映射。

- `sample_id` 在批次内唯一，`claim_id` 在报告内唯一。原文位置 `span` 按 Python 字符下标从 0 起算，左闭右开。检查器核对切片与原文是否相同，未覆盖的非空白文本触发复核。
- `reported`、`revenue`、`roe` 的数值用十进制字符串，未知值用 `null`。已知指标必须声明全部字段。财务增额以亿元计，增长率以百分数计，ROE 变化以百分点计。
- `snapshot.prior` 和 `snapshot.current` 分别列出两周每张订单对应的支付笔数。示例 `[0, 1, 2]` 有 3 张订单、3 笔支付、2 张有支付记录的订单。空数组表示确认无订单，`null` 表示无证据。有支付记录无法证明支付成功。
- 建议单独拆成 `advice` 主张。当前没有建议依据验证器，建议一律转复核。未知指标或方法保留为 `UNKNOWN`，不会掩盖其他已确认的冲突。

每个批次包含 `manifest.json`、`check_manifest.json`、`coverage.json`、`findings.json` 和 `verdict.json`。重评时会校验文件摘要。样本缺失、输入或快照摘要不一致的记录列为不可比。请自行保留对应的输入快照，批次中只保存摘要和检查证据。

## 离线核验 Fin 任务

按[导入说明](src/agentlens/adapters/FIN_BUNDLE.md)在本地读取获授权的开发轨迹，在独立环境中运行各模块。轨迹包可能含原文和工具返回，请保存在私有目录。默认的周报核验命令保持不变。

- [年报筛选](src/agentlens/checks/fin_screen.md)演示如何复算逐年选择和比较结果。显示值相同时要回到未舍入数值。
- [预算诊断](src/agentlens/diagnosis/fin_closing.md)按请求发起前的状态复算可用额度。应用层回执不能证明供应商实际扣款。
- [版本回归](src/agentlens/evaluation/FIN_REGRESSION.md)按匿名位置比较两个开发版本，附可直接运行的合成示例。

## 开发与验收

```powershell
uv run --locked pytest -q
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked mypy
uv build --wheel
```

从 [service.verify](src/agentlens/service.py) 可以顺着主流程阅读代码。

| 模块 | 职责说明 |
| --- | --- |
| [contracts.py](src/agentlens/contracts.py) | 严格数据契约（`Decimal`、原文跨度、恢复关系、10 类归因诊断） |
| [adapters](src/agentlens/adapters) / [claims](src/agentlens/claims) | 结构化样例、Jaffle Shop、Fin JSONL、AgentRx 轨迹无标签接入；原文覆盖与 M2 主张抽取护栏 |
| [metrics](src/agentlens/metrics) | 指标注册表与 `Decimal` 独立复算（订单、支付、已付订单、财报派生） |
| [checks](src/agentlens/checks) | 必检清单声明、`sqlglot` AST 只读沙箱与 `M-A`/`M-B`/`M-C` 语义变异验证 |
| [diagnosis](src/agentlens/diagnosis) | AgentRx 10 类归因体系、约束生成与违规日志审计、A/B 同前缀配对裁判 |
| [policy.py](src/agentlens/policy.py) / [persistence.py](src/agentlens/persistence.py) | 纯函数防漏检聚合策略；独立 SQLite 业务库（`UNIQUE(request_key)` 幂等与只追加人审） |
| [llm](src/agentlens/llm) / [workflow](src/agentlens/workflow) | LangChain 结构化调用与美元预算熔断边界；LangGraph 5 节点工作流与 `SqliteSaver` 跨进程恢复 |
| [evaluation](src/agentlens/evaluation) / [storage.py](src/agentlens/storage.py) | 冻结五件套原子落盘、离线重评与 Diff、SQL 变异消融与独立标签评分器（M6） |

新增指标时先在 [tests](tests) 写正常、反例、缺证、删项和不变量用例，再添加 `MetricSpec`、计算函数并注册到 [registry.py](src/agentlens/metrics/registry.py)。调整口径时更新指标版本；调整聚合策略时更新 `POLICY_VERSION` 并对冻结批次离线重评。核心领域层通过 AST 单测强制保持零框架、零网络、零标签依赖。

## 当前边界

- **已完成并验证**：确定性指标复算、防漏检三件套（`Coverage` / `CheckManifest` / `Finding.lifecycle`）、真实 SQLite + `sqlglot` + M-A/M-B/M-C 三算子变异沙箱与 42 隐蔽错法消融、`T06a–T06d` 四态受控回放、`Fin` JSONL 适配、`llm/` 记账熔断边界、M2 抽取与支付状态歧义护栏、LangGraph 5 节点工作流 + `SqliteSaver` 跨进程恢复幂等（`T07`）、AgentRx `holdout-38` 第 1 轮盲测与负结果归因、以及 10 题/30 报告业务 `R/L/H` 在线实测对照。
- **尚未完成（诚实边界）**：AgentRx `holdout-38` 尚未补跑第 2、3 轮方差与逐步前缀 C 组；业务 30 份报告以受控注入样例为主（v2 复测在观察 v1 解析报错后进行，两版结果均在评测报告并列披露）；v1.5 统计显著性检验（McNemar/Kappa）与 v2 专职 7B 小裁判微调仍在后续路线图中。

[评测报告](EVALUATION_REPORT.md) · [数据边界](data/README.md) · [实验登记](experiments/README.md)
