# 双公司年报逐步筛选

`derive_screen` 接收已声明的任务和年报观测。首步在给定闭区间取最高或最低的年份，年度同值取较早者。后续每步只看上一步选年和下一年，最后输出指定百分比的两列。按未舍入的第二列比较两家公司，完全并列时保留待核。

以下合成例子中，两家公司最后都显示 8.00%，但第二家原值更高。

```python
from datetime import date
from decimal import Decimal

from agentlens.checks.fin_screen import (
    Observation,
    ScreenPlan,
    Selection,
    derive_screen,
    inspect_calls,
    inspect_screen,
)

plan = ScreenPlan(
    ("000001", "000002"),
    2020,
    2021,
    (Selection("sales", "T", True),),
    "ratio",
    ("a", "b"),
    "higher",
)
cells = []
for code, value in zip(plan.codes, ("7.999", "8.001"), strict=True):
    cells.extend(
        [
            Observation(code, date(2020, 12, 31), "sales", 12),
            Observation(code, date(2021, 12, 31), "sales", 11),
            Observation(code, date(2020, 12, 31), "ratio", 5),
            Observation(code, date(2021, 12, 31), "ratio", Decimal(value)),
        ]
    )
reference = derive_screen(plan, cells)
answer = (
    '{"rows":[{"code":"000001","T":2020,"a":5.00,"b":8.00},'
    '{"code":"000002","T":2020,"a":5.00,"b":8.00}],"unit":"%","higher":"000002"}'
)
assert reference.winner == "000002"
assert inspect_screen(answer, reference).status == "pass"

calls = [
    dict(code=code, step=step, metric=metric, period="annual", start=2020, end=2021)
    for step, metric in ((1, "sales"), (2, "ratio"))
    for code in plan.codes
]
assert inspect_calls(calls, reference).status == "pass"
```

- 只接受 12 月 31 日且 `period="annual"` 的年报行。调用方负责从可信字典确认原始列、源单位和适用行业。整数或 `Decimal` 保持原始精度，百分数按原单位提供。缺少、重复、非有限值和浮点观测不能直接产生确定的选年。
- `reference.steps` 保留每家公司的候选序列和实际选年。无法确定年份时，下游区间保留未知。列名和别名来自任务，交付检查沿用 [fin_delivery](fin_delivery.md) 的严格 JSON、两位小数和原单位绝对容差 0.00500001。
- `inspect_calls` 只检查投影中可见的成功查询。每一行恰有示例中的六个字段，序号从 1 开始，按公司分别核对，允许公司之间交错。额外字段保留待核，无投影传 `None`，明确没有任何成功调用传空列表。判定与交付独立，不能据此推断调度、等待、失败尝试或工具真实返回值。
