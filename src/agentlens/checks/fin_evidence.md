# 财务证据复算

`agentlens.checks.fin_evidence` 接收结构化问题、观测和报告主张，仅使用 Python 标准库。调用方先确定实体、指标、期间、证据可见范围和数字语义。以下为合成数据。

```python
from decimal import Decimal

from agentlens.checks.fin_evidence import Claim, Observation, Question, assess, compare, recompute

question = Question("roe_weighted", ("e1",), 2021, 2023)
observations = [
    Observation(5, "e1", f"{year}-12-31", "roe_weighted", "percent", Decimal(value))
    for year, value in [(2021, "15"), (2022, "9"), (2023, "12")]
]
basis = recompute(question, observations, before=8)
claim = Claim("mean.e1", Decimal("12.00"), "%", denominator=3)
checks = {claim.key: compare(basis, claim)}
assert checks["mean.e1"] == "match"
assert basis.facts["mean.e1"].sources == (5,)
assert assess(basis, checks, reported=True) == "no_error"
assert assess(basis, checks, reported=True, strict_decline=("e1",)) == "report_error"
assert basis.reversals["e1"] == (2023,)
```

- `before` 指候选报告的全局位置，只纳入此前的证据。调用方须先排除未对当前会话公开的子任务。对 `fin-bundle-v1`，财报观测来自 `bundle.evidence.financials`，可用 `bundle.locator(index)` 回查位置。日度行情需要在同一执行前缀内另行核对完整序列，禁止用预览或模型输出代替。
- `debt_to_asset` 与 `revenue` 查单一公司年报。`roe_weighted` 先按公司逐年等权，再等权合并各公司未舍入的均值。加权和摊薄 ROE 分开，年报百分数按百分数存储。首尾降幅为百分点，逐年下降须所有相邻年度均下降。
- `annual_pb` 按自然年分别求 PB 均值，合并严格大于年均值的日数，再除以有效交易日总数。`conditional_pb` 先按日期内连接、剔除任一列为空的日期，再用全样本均值和中位数计算。分母为后复权收盘价高于均值的日数，分子在其中再要求 PB 高于中位数。
- 仅支持完整自然年口径。日度数据完整性、原始记录单位、快照覆盖和主张语义须由调用方核实。`coverage` 为独立已知的快照年限。单次工具未查某年不能证明快照未覆盖。未知单位、来源冲突、缺年和零分母不可直接按通过计。
- `compare` 按报告末位四舍五入核对值及传入的单位、年份、分子与分母。`assess` 汇总本报告的检查项，主指标键为 `basis.target`。只有明确存在前序异常且后来有独立支持时才传 `recovered=True`。状态限定于传入的主张，未覆盖的文字、故障因果和模型能力需另行评估。
