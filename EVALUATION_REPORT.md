# AgentLens 实验与评测报告（v1.1）

> **发布日期**：2026-12-19  
> **代码基线**：`agentlens v0.1.0`（`ruff` / `mypy --strict` / `pytest 82/82` 全绿）  
> **在线模型配置**：`deepseek-chat`（`https://api.deepseek.com/v1`，`temperature=0.0`，`method=function_calling`，`include_raw=True`）  
> **实测总 API 开销**：约 **`$0.57`**（涵盖 `debug` 3 条、`pilot-6` 6 条、`holdout-38` 38 条与业务全集 30 份报告 v1/v2 对照，全程 `0%` API 崩溃）

---

## 核心结论摘要

本项目围绕两个必须**分开计分**的核心评测问题展开实证研究——① **未知质量的数据分析报告门禁（Business Verification）**，② **已知失败的长轨迹根因定位（AgentRx Attribution）**。四组实验共同指向一条核心工程结论：

> **向大模型提供“额外证据”是否产生正收益，根本取决于证据本身的可靠性与召回率（Verifiable vs. Non-Deterministic Evidence）。**
>
> 1. **确定性硬证据带来显著正收益（业务核验 Track B + SQL 变异消融）**：在 42 个“数字碰巧算对但 SQL 写错”的隐蔽样本上，仅核对数字检出率为 **0.0%**，单一追加支付变异（`M-A`）仅 **14.3%**，补齐无支付订单变异（`M-B`）后检出率跃升至 **100.0%（42/42）** 且合法 SQL 误报率为 **0/12（0.0%）**、单查询平均耗时 **6.5–8.1 ms**。将该确定性重算与 SQL 变异沙箱接入混合核验系统 `H` 后，在 10 题 / 30 份业务报告上，同一个 `deepseek-chat` 模型从直出基线 `L` 的 **19/30（63.3%）** 提升至 **`H v2` 的 30/30（100.0%）**，错误放行 0、正确误拦 0、缺证放行 0。
> 2. **低成本模型自产的“软违规日志”可能产生负收益（论文复现 Track A）**：在微软 **AgentRx（EMNLP 2026）** Magentic-One `holdout-38` 盲测中，使用 `deepseek-chat` 一次性扫描百步长轨迹生成违规日志再喂给同级裁判（B 组），并未复现原论文 GPT-5 的提升，反而出现轻微退化（严格步数命中 `26.3% → 23.7%`，类别命中 `36.8% → 26.3%`，交集步距 `16.47 → 19.97`）。逐条 Bad Case 剖析揭示了具体机理：**违规日志漏检早期根因 + 裁判锚定偏置（Violation-Log Anchoring Bias）**。

---

## 实验一：SQL 语义变异算子消融（离线确定性，0 API 成本）

### 1.1 研究动机与 120 组合成配置发现
传统 Text-to-SQL 评测高度依赖执行准确率（Execution Accuracy），但在真实周报快照中，错误 SQL 经常因数据巧合产出正确数字（例如 Jaffle Shop 前 14 个完整自然周中，有 **5 周** 错误的联表 `COUNT(*)` 行数恰好等于去重订单数）。

进一步对 1–4 张订单、每单支付笔数 $\in \{0, 1, 2\}$ 的全部 **120 种合成数据配置** 进行穷举测试发现：
- 当统计指标为**支付笔数**、Agent 误用 `LEFT JOIN payments` + `COUNT(*)` 时，有 **30 / 120 种配置**（所有订单均有 $\ge 1$ 笔支付）恰好算出与正确支付笔数完全一致的数字；
- 仅运行单一“给已有已付订单追加 1 笔支付（`M-A`）”变异时，这 30 种配置 **30 / 30 全部漏放**（因为 `COUNT(*)` 也同步 `+1`）；
- 引入“新增 1 张无支付订单（`M-B`）”变异后，`LEFT JOIN COUNT(*)` 把空支付行计入导致结果 `+1`（违背支付笔数 `Δ = 0` 不变量），**30 / 30 全部暴露**。

### 1.2 三算子语义矩阵与 4 策略消融结果
在只读 SQLite `:memory:` 克隆副本 + `sqlglot` AST 只读安全门禁 + C 层 `set_authorizer` 沙箱上，对 **42 个数字碰巧正确的隐蔽 SQL 错法**（涵盖 `LEFT JOIN COUNT(*)` 冒充支付/订单、`INNER JOIN` 丢未付订单、已付订单漏 `DISTINCT`、订单与已付订单口径混淆）与 **12 个合法 SQL 对照** 进行消融：

| 校验策略 | 启用变异算子 | 隐蔽 SQL 错法检出率（Hidden Kill Rate） | 合法 SQL 误报率（FPR） | 单查询平均耗时 |
| :--- | :--- | :---: | :---: | :---: |
| `digits_only` | 无（仅核对当前快照数字） | **0 / 42 (0.0%)** | 0 / 12 (0.0%) | 1.42 ms |
| `digits_plus_MA` | `M-A`（已付订单 +1 支付） | **6 / 42 (14.3%)** | 0 / 12 (0.0%) | 3.57 ms |
| `digits_plus_MA_MB` | `M-A` + `M-B`（新增无支付订单） | **42 / 42 (100.0%)** | 0 / 12 (0.0%) | 8.12 ms |
| `digits_plus_MA_MB_MC` | `M-A` + `M-B` + `M-C`（无支付订单转首付） | **42 / 42 (100.0%)** | 0 / 12 (0.0%) | 6.50 ms |

- **安全拦截验证**：`sqlglot` AST 审计在单测中 100% 拦截 9 类危险输入（空语句、`DROP`、`DELETE`、`INSERT`、`UPDATE`、`PRAGMA`、`ATTACH`、多语句分号注入、`load_extension`）。
- **可复现命令**：`uv run --locked agentlens demo`、`uv run --locked pytest tests/test_sql_mutation.py tests/test_business_eval.py -v`。

---

## 实验二：业务报告核验三方对照（`R` vs `L` vs `H`，10 题 / 30 份报告）

### 2.1 数据集隔离与三方案定义
- **样本切分**：构造 10 个独立业务问题 × 3 版本（`correct → PASS`、`error → BLOCK`、`missing_evidence → REVIEW`），共 **30 份报告**；**先按指标模板分组再切分**，确保开发集（6 题 18 份：`TPL-ORD / TPL-PAY / TPL-FIN-REV / TPL-ADV-ORD`）与留出集（4 题 12 份：`TPL-WITH-PAY / TPL-PAY-AMBIG / TPL-INNER-JOIN-DROP / TPL-FIN-DECLINE`）模板完全不重叠，且不复用已看过的 `T01–T06`。输入与标签物理隔离在 `data/business_eval/inputs/` 与 `labels/`。
- **三组方案**：
  - **`R`（纯规则基线）**：直接使用结构化指标输入 + `Decimal` 重算 + SQL 变异矩阵，代表**已知口径下的确定性上限**；
  - **`L`（直接模型基线）**：把问题、报告原文、可见 SQL、证据、指标定义和只读快照直接交给 `deepseek-chat` 判定；
  - **`H`（AgentLens 混合核验）**：`deepseek-chat` 执行 M2 自然语言主张抽取 + 确定性支付状态歧义护栏 → M3/M4 独立重算与 SQL 变异矩阵 → M5 纯函数策略与防漏检门禁（`Coverage` + `CheckManifest`）。

### 2.2 实测结果总表（含 v1 → v2 透明迭代留痕）

| 数据集与方案 | 精确判定 | 错误放行率 | 正确误拦率 | 正确转复核 | 缺证放行率 | 复核负担 | 技术失败率 | 总费用 / P95 延迟 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Dev (18) · R**（已知口径上限） | 18/18 (100%) | 0/6 | 0/6 | 0/6 | 0/6 | 6/18 (33.3%) | 0/18 (0%) | `$0.0000` / 20 ms |
| **Dev (18) · L**（直出 DeepSeek） | 10/18 (55.6%) | 0/6 | **1/6 (16.7%)** | **2/6 (33.3%)** | **1/6 (16.7%)** | 7/18 (38.9%) | 0/18 (0%) | `$0.0075` / 2,013 ms |
| **Dev (18) · H v2**（AgentLens） | **18/18 (100%)** | **0/6** | **0/6** | **0/6** | **0/6** | **6/18 (33.3%)** | **0/18 (0%)** | `$0.0085` / 1,155 ms |
| **Holdout (12) · R** | 12/12 (100%) | 0/4 | 0/4 | 0/4 | 0/4 | 4/12 (33.3%) | 0/12 (0%) | `$0.0000` / 38 ms |
| **Holdout (12) · L**（直出 DeepSeek） | 9/12 (75.0%) | 0/4 | 0/4 *(v1曾1/4)* | **2/4 (50.0%)** | 0/4 | **7/12 (58.3%)** | 0/12 (0%) | `$0.0049` / 2,155 ms |
| **Holdout (12) · H v1**（首跑基线） | 8/12 (66.7%) | 0/4 *(最坏1/4)* | 0/4 *(最坏1/4)* | 1/4 (25.0%) | 0/4 *(最坏1/4)* | 4/12 (33.3%) | **3/12 (25%)** | `$0.0042` / 1,401 ms |
| **Holdout (12) · H v2**（修复复测） | **12/12 (100%)** | **0/4** | **0/4** | **0/4** | **0/4** | **4/12 (33.3%)** | **0/12 (0%)** | `$0.0055` / 2,129 ms |

### 2.3 误差分析与 v1 → v2 工程迭代记录
1. **为什么直接问大模型 `L` 在全量 30 份上仅得 19/30（63.3%）？**
   - **误拦好报告**：在 `Q04-correct`（及 v1 跑次中的 `Q07-correct`）上，模型自行核算数组/SQL 出错，将正确报告误判为 `BLOCK`；
   - **漏放缺证报告**：在 `Q04-missing_evidence`（数字碰巧对但方法未知且无 SQL）上，直接给出了 `PASS`；
   - **不敢对明确错误拍板，大面积甩锅给人工**：在 `Q05-error`（营收增额 `18亿` vs `20亿`）、`Q06-error`（联表膨胀 `9→6` vs `8→6`）和 `Q10-error`（正负号颠倒 `+25亿` vs `-25亿`）上全部退回 `REVIEW`，并在 `Holdout` 把 `50%` 合法报告推给人工，复核负担高达 **58.3%**。
2. **`H v1 → v2` 的真实工程排障过程**：
   - 在 v1 首跑 `Holdout` 时，`H` 虽然在正常完成的 9 例中答对 8 例（0 误拦、0 漏放），但出现 **3/12（25%）技术失败（`FAILED`）**——报错全部指向 `expected fields ('delta', 'growth', 'roe_pp')` 或 `('prior', 'current', 'pct')`：模型在自然语言抽取时将同一指标的多个字段拆散或省略了未提及字段键名；同时发现异常分支漏记了 M2 的 API 费用。
   - 升级至 `m2-claims-v2`（明确同指标字段合并规则、注入 Trace 已核验证据 ID 供 `advice` 引用、缺字段补 `None` 转 `UNKNOWN` 而非整条崩溃，并修复失败分支记账）后，在 `Dev`（18/18）与 `Holdout`（12/12）上技术失败率降至 **0%**，全量达成 **30/30（100%）**，总花费仅 **`$0.014`**。
   - *透明性说明*：由于 v2 修复前已观察过 v1 `Holdout` 的 3 例解析报错，本表同时保留 v1 与 v2 两行实测数据，不将复测结果宣称为从未观察过的盲测上限。

---

## 实验三：Microsoft AgentRx（EMNLP 2026）复现与负结果深挖

### 3.1 公开数据核查与两项一手发现
锁定上游固定提交 `7a18c79708e7671be15124460f4f7296107c2a55`（`magentic_one_ground_truth.json` SHA-256：`d10edefb004a2f1e59e8f487a0f0de5f4e6a60c1f2f713b49e6a422402019eae`），离线复算与原论文表 1/图 2 核对一致（44 条轨迹、295 次失误、30/44 多失误、17/44 根因晚于首次失误、8/44 位于首末失误之间、末步基线命中 9/44 = 20.5% / 平均步距 35.66），并定位出两项公开数据实现差异：
1. **根因 ID 类型不一致（43/44 → 44/44）**：轨迹 `08cae58d-4084-4616-b6dd-dd6534e4825b` 的 `root_cause.failure_id` 为字符串 `"1"`，而 `failures[].failure_id` 为整数 `1`；直接按原类型键关联会静默丢失 1 条真值，必须在 M6 加载器中强制 `str()` 规范化并写入回归测试。
2. **中位数 `31.5` 与论文第 2 节 `33` 的来源核查**：审查官方 `agentrx/ir/trajectory_ir.py` 的 `magentic_ir`，确认其严格按 **1 事件 = 1 步、无过滤** 转换；同时发现 `magentic_dataset/` 目录实际包含 **58 个**轨迹 JSON（全 58 条中位数为 `32.5`），标注文件覆盖其中 44 条（总计 2,201 步，中位数 `31.5`）。差异来自数据收录/统计口径而非预处理漏过滤。
3. **第 10 类 `Inconclusive` 独立建模**：依据官方 `judge.py` 补齐 10 类分类体系，在预测与评分中将合法拒答（`outcome="inconclusive", category=10, step=None`）与解析/超时技术失败（`outcome="failed", category=None, step=None`）彻底分离。

### 3.2 `pilot-6` 试跑排错与 `holdout-38` 盲测主表
按种子 42 分层切分固定清单 `pilot-6`（SHA-256：`46888bc9...`）与 `holdout-38`（SHA-256：`e4a56a3d...`）。
- **`pilot-6` 试跑（6 条 × 1 轮，`$0.0472`，0% 失败）** 提前暴露了两个可修复问题：① 原先 `36,000` 字符上限将 91 步长轨迹 `c7afe008` 在第 44 步截断，导致 A 组输出 `Inconclusive`；② 过严约束在 `f88066d2` 上将 Step 5 正常初次搜索标为活跃违规，把 B 组从 Step 17 拉偏至 Step 5。
- 严格**仅基于 `pilot-6`** 放宽截断至 `4,000 / 120,000` 字符并迭代 `agentrx-constraints-v2`（禁止将正常初次探索标为活跃违规）后，在从未查看过的 **`holdout-38`** 上完成第 1 轮完整盲测（114 次调用、1,694,367 input / 42,788 output tokens、总费 **`$0.5046`**、耗时 3m32s、0% 失败）：

| 实验组与来源 | 模型与轮次 | 严格步数命中 | ±3 步命中 | 类别命中 | 有效 / 拒答 / 失败 | 平均步距（交集步距） |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| 原论文表 4 · A（参考） | GPT-5, 3轮 (N=44) | 32.6 ± 1.3% | — | 35.6 ± 1.3% | — | 22.5 ± 3.0 |
| 原论文表 4 · B（参考） | GPT-5, 3轮 (N=44) | 34.8 ± 1.1% | — | 38.6 ± 1.9% | — | 15.8 ± 1.6 |
| **本项目盲测 · A（Baseline）** | `deepseek-chat`, R1 (N=38) | **10/38 (26.3%)** | **17/38 (44.7%)** | **14/38 (36.8%)** | 94.7% / 5.3% / 0% | **16.47**（N=36: **16.47**） |
| **本项目盲测 · B（+ Violation Log）** | `deepseek-chat`, R1 (N=38) | 9/38 (23.7%) | 15/38 (39.5%) | 10/38 (26.3%) | 97.4% / 2.6% / 0% | 20.19（N=36: 19.97） |

- **成对计数**：`B 纠对 = 1`，`B 改错 = 2`，`B 步距更近 = 6`，`B 步距更远 = 9`，`Inconclusive` 净变化 `-1`。

### 3.3 负结果深挖：为什么同级低成本模型下 B 组反而弱于 A 组？
逐条比对 `holdout-38` 的成对样本与违规日志后，机理非常明确：

1. **B 组成功纠错例（`2dfc4c37-fec`，真值 Step 17 / Cat 4）**：
   - A 组误判 Step 13（怀疑点错了票房排序链接）；
   - B 组违规日志精准指出 Step 13 表格明明列出第 10 名是《鬼灭之刃》（\$49.5M）、第 11 名是《神奇女侠 1984》（\$46.8M），但 Step 17 助手漏掉了第 10 名导致 Top 10 重叠数算错，成功把裁判从 Step 13 纠回 **Step 17 / Cat 4**。
2. **B 组退化根因——违规日志召回缺口诱发「裁判锚定偏置（Violation-Log Anchoring Bias）」**：
   - **`08cae58d-408`（真值 Step 5 / Cat 1）**：A 组通读全轨迹一眼命中 Step 5（无视用户 `"According to Google Finance"` 要求）；B 组约束检查器漏检 Step 5、从 Step 12（MacroTrends）才开始记活跃违规，裁判被违规列表首条强烈锚定，改判为 **Step 12 / Cat 4**。
   - **`797f7a5b65ca`（真值 Step 7 / Cat 4）**：A 组精准命中 Step 7；B 组在百步长轨迹中漏检 Step 7、直到 Step 44/63 才记违规，将裁判一路拉偏到 **Step 63 / Cat 1**（单条拉差 56 步）。
   - **`0ec4371851b9`（真值 Step 10 / Cat 4）**：A 组猜 Step 9（仅差 1 步）；B 组检查器从 Step 26 才开始记违规，把裁判从 Step 9 拉偏到 **Step 26**。

**技术决策（遵循立项预设的“会推翻方案的证据”条款）**：在选用 `deepseek-chat` 这类低成本模型做开放域长轨迹归因时，**不应盲目上线单次全轨迹软违规日志（B 组）**；默认保留无证据基线 A，后续仅在引入更强约束模型、逐步前缀约束（C 组）或确定性工具/状态校验器后再重新评测 B/C 收益。

---

## 实验四：工程可靠性与防漏检验证汇总

| 验收项 | 验证机制 | 实测结果 |
| :--- | :--- | :--- |
| **架构与防泄漏红线** | AST 静态扫描（`test_domain_stays_offline`、`test_inference_layers_never_import_evaluation_labels`） | 领域层 0 网络/0 框架依赖；M1–M5 0 标签导入 |
| **防漏检三件套（`E7`）** | `Coverage` + `CheckManifest` + `Finding.lifecycle` 逐项删减测试（`test_anti_omission.py`） | 删除任意必检项或遗漏原文句绝不静默 `PASS` |
| **受控单因素回放（`T06a–T06d`）** | 父运行磁盘字节只读校验 + 四态逐步修复 + 幻觉证据 ID 拒收 | `BLOCK → BLOCK(旧文) → REVIEW(留建议) → PASS`，父目录零改动 |
| **离线批量 Diff（`T08`）** | 冻结五件套 SHA-256 完整性校验 + `(sample_id, claim_id, check_id)` 稳定键对比 + monkeypatch 禁用上游 | `E1/E2/E5` `REVIEW → BLOCK`，`llm_calls = 0` |
| **跨进程恢复与幂等（`T07`）** | 4 次真实 OS 子进程（启动中断退出 → 新进程 `SqliteSaver` 恢复 → 重复提交验证 `UNIQUE(request_key)`） | 跨进程无损恢复，业务表严格只落 1 条记录，机器原判不被覆写，人审只追加 |
| **全量自动化 CI** | `ruff format` + `ruff check` + `mypy --strict` (49 files) + `pytest` + `uv build` | **82 / 82 通过**，Wheel 构建成功 |

---

## 已知局限与后续路线

1. **论文单轮方差**：当前 `holdout-38` 完成了 1 轮完整盲测（受单次 `$1.00` 预算熔断约束），尚未补齐第 2、3 轮样本标准差，也未运行逐步前缀约束（C 组）。
2. **业务基准规模与标注**：30 份业务报告以受控人工注入故障为主、单人按独立计算建立真值，尚未接入真实生产线上自然分布与多位专家一致性标注；`Fin-Research-Agent` 样例基于公开财务原值重构事件流。
3. **下一步深化方向（v1.5 / v2）**：
   - **v1.5（零 GPU 评测算法增强）**：为 M6 补充配对 **McNemar 精确检验 / Bootstrap 95% 置信区间 / Cohen's Kappa**，并开展基于 `AgentLens` Verifier 的 **Best-of-N（Test-Time Scaling）** 实测；
   - **v2（模型与多 Agent 深化）**：补满 `holdout-38` 3 轮配对，接入第二个独立被测 Agent，并在明确成本/精度瓶颈后基于非留出数据微调轻量专职裁判模型（`AgentLens-Judge-7B/8B`）。

---

## 复现指南

```powershell
# 1. 零成本离线全量验收与 90 秒演示（无需 API Key）
uv sync --locked
uv run --locked pytest -q
uv run --locked agentlens demo

# 2. 复制 .env.example 为 .env 并填入 API Key 后复现实时对照实验
# 2a. 构建 10 题/30 份业务基准并运行 R / L / H 对照
uv run --locked python -m agentlens.evaluation.business_cli build --out data/business_eval
uv run --locked python -m agentlens.workflow.business_rlh --input data/business_eval/inputs/holdout.json --scheme R --out experiments/exp02_holdout
uv run --locked python -m agentlens.workflow.business_rlh --input data/business_eval/inputs/holdout.json --scheme L --out experiments/exp02_holdout
uv run --locked python -m agentlens.workflow.business_rlh --input data/business_eval/inputs/holdout.json --scheme H --out experiments/exp02_holdout
uv run --locked python -m agentlens.evaluation.business_cli score experiments/exp02_holdout --labels data/business_eval/labels/holdout_labels.json --split holdout

# 2b. 克隆固定提交 AgentRx-src 后运行 pilot-6 / holdout-38 A/B 盲测与离线评分
uv run --locked python -m agentlens.workflow.agentrx_runner --split holdout --rounds 1 --out experiments/exp01_holdout_r1
uv run --locked python -m agentlens.evaluation.agentrx_cli experiments/exp01_holdout_r1 --split-file data/agentrx/split-v1/holdout-38.txt
```
