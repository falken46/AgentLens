# 年报数值与期间定位

`inspect_alignment` 用于检查报告中的值与已确认的年报原数之间的对应。它为现有交付检查提供定位信息，不能单独决定完整报告是否合格。

```python
from decimal import Decimal

from agentlens.checks.fin_alignment import Claim, Evidence, Target, inspect_alignment

columns = (
    Target("A", "early", 2018, "margin", "%"),
    Target("A", "late", 2019, "margin", "%"),
)
data = (
    Evidence("A", 2018, "margin", "%", Decimal("8.111"), 3),
    Evidence("A", 2019, "margin", "%", Decimal("6.666"), 3),
)
claims = (
    Claim("A", "early", Decimal("6.67"), 2018),
    Claim("A", "late", Decimal("8.11"), 2019),
)
result = inspect_alignment(columns, data, claims, before=5)
assert all(r.pattern == "other_year" and r.reciprocal for r in result)
assert result[0].candidates[0].year == 2019
```

- 调用方按任务与独立来源声明目标公司、列名、年、指标和单位。传入正整数全局位置，仅纳入严格早于 `before` 且对当前核验范围可见的证据。调用方负责区分子任务本地观测、父任务收到的摘要和事后复盘真值。
- `Claim.year` 表示答复明确声称的年份，若没有明确说法可省略。结果分开返回 `year_ok` 与 `value_ok`。默认对年报原数做两位四舍五入再匹配答复，原始值核对使用 `places=None`。显示位数、单位呈现、缺省字段语义和排名仍由原判分器负责。
- 同指标同单位且在已声明范围内才参与比对。其他年份、其他公司、跨公司跨年只有互为唯一候选时才标 `reciprocal`。它描述两列可观察到的关系，无法归因内部算法。
- 原数或展示值重复时保留 `ambiguous`，即使已能判定交付值对错。证据不完整、冲突或晚于报告不会确认唯一来源。空答和缺少的字段在本模块均记为 `missing_claim`，需要结合交付检查区分。存在已知且合规的 null 时应先应用缺失规则，只对有值的列做定位。
