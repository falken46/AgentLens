# 核验财务陈述

`verify_report` 使用 [fin_evidence](fin_evidence.md) 的数值复算，将四件事分开记录。

| 字段 | 含义 |
| --- | --- |
| `retrieval` | 是否取到目标主体、期间和指标。可为完整、部分、缺失或有独立证明的范围外 |
| `delivery` | 是否实际交付答案、说明限制或没有输出。限制说明本身能否成立另见 `limitation_appropriate` |
| `evidence` | 现有观测是否足以判定主张。矛盾陈述也可以有充分的反证 |
| `correctness` | 所核验陈述受支持、被反驳、待判或不适用。未交付时不替执行者补答 |

以下合成报告给出了正确均值，但错误地声称逐年上升。

```python
from decimal import Decimal

from agentlens.checks.fin_claims import Report, Trend, verify_report
from agentlens.checks.fin_evidence import Claim, Observation, Question

q = Question("roe_weighted", ("e1",), 2020, 2022)
rows = [
    Observation(4, "e1", f"{y}-12-31", "roe_weighted", "percent", Decimal(x))
    for y, x in [(2020, "8"), (2021, "14"), (2022, "11")]
]
report = Report(
    "answer",
    claims=(Claim(q.target, Decimal("11.00"), "%", denominator=3),),
    period=(2020, 2022),
    trends=(Trend("e1", "roe_weighted", 2020, 2022, "up", "strict"),),
)
result = verify_report(q, rows, report, before=7)
assert result.retrieval == "complete" and result.delivery == "answer"
assert result.evidence == "sufficient" and result.correctness == "contradicted"
assert result.findings[-1].period == (2021, 2022)
assert result.findings[-1].sources == (4,)
assert not result.complete_answer
```

调用方先把已核实的报告语义、可见来源及实体映射转换成结构化参数。使用从 1 开始的全局事件位置，`before` 之后及该位置本身的观测不能支持本条陈述。需在传入前隔离其他会话和尚未交回的子任务。

- 趋势可选逐期严格变化 `strict`、允许持平的逐期变化 `weak` 或首尾对比 `net`。金额、百分数与百分点按明示单位核对。用 `period` 表示题目报告年份，用 `sample_window` 表示声称的有效交易样本首末日。
- 行情仅支持完整自然年。调用方应先检查数据文件、请求范围和返回元数据，再用 `Context.series` 传入各字段对应的 `Series`。仅有摘要、预览或不完整窗口会导致证据不足。
- `observation_gap` 需要能对应当前问题的在先 `Limit` 事件。其判断范围限于本轮未能取得数据，不能推出其他时间或其他环境也没有数据。`outside_snapshot` 需要独立可信的范围证明，`Scope` 的快照、指标及范围均受校验。只从受信配置获取 `Context.trusted` 摘要，不能把报告自己提供的声明当作可信来源。查询到的最后一年不代表快照上限。
- `status` 用于与旧四分类对照。`complete_answer` 仅在取数完整、确有答案、证据充分且核验陈述受支持时为真。合理说明限制仍然可能没有完成数值交付。所有判断仅限传入的主张。
