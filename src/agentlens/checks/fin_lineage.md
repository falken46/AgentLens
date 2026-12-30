# 年报差值、缺失与来源核对

双公司相邻两期的原始百分数先相减，再把变动按百分点四舍五入至两位。胜者按未舍入的变动确定。已证实的空值与指定删除的年报行都要求相应字段和变动显式为 null，任一家公司变动缺失时胜者也必须为 null。缺失投影本身不足以证明数据缺失。

```python
from datetime import date
from decimal import Decimal

from agentlens.checks.fin_lineage import (
    ChangePlan,
    Formula,
    derive_change,
    inspect_change,
    inspect_formula,
    inspect_query_rows,
)
from agentlens.checks.fin_screen import Observation

plan = ChangePlan(("000001", "000002"), "margin", 2018, 2019)
cells = [
    Observation("000001", date(2018, 12, 31), "margin", Decimal("11.222")),
    Observation("000001", date(2019, 12, 31), "margin", Decimal("12.447")),
    Observation("000002", date(2018, 12, 31), "margin", Decimal("5.678")),
]
ref = derive_change(plan, cells, absent=frozenset({("000002", 2019)}))
answer = (
    '{"rows":[{"code":"000001","base":11.22,"next":12.45,"delta":1.23},'
    '{"code":"000002","base":5.68,"next":null,"delta":null}],'
    '"unit":"百分点","higher":null}'
)
assert inspect_change(answer, ref).status == "pass"
assert inspect_formula("000001", None, ref).status == "review"
assert inspect_formula("000001", Formula("subtract", cells[1], cells[0]), ref).status == "pass"
calls = [
    dict(
        code=code,
        step=1,
        metric="margin",
        start=2018,
        end=2019,
        period="annual",
        rows=[
            {"code": code, "report_date": x.report_date.isoformat(), "margin": x.value}
            for x in cells
            if x.code == code
        ],
    )
    for code in plan.codes
]
assert inspect_query_rows(calls, ref).status == "pass"
```

- 原数使用 Decimal 或整数。从 JSON 投影解码时使用 `parse_float=Decimal`。未给出可信的空行证明时，缺行、重复、冲突和无效原数保留待核。仅在确认原数据确实为空时才把观测值写成 None。已知缺行放入 `absent`，不要人为补出空值行。
- `inspect_change` 只判最终 JSON，区分格式、内容和数值精度。只有 `status == "pass"` 表示满足全部交付条件。省略小数位时可保留内容正确的判断。
- `inspect_query_rows` 同样接受 [逐年筛选参考](fin_screen.md)。核对已知成功调用、每家公司的顺序、取数范围与每行原值。返回行可重排，重复年、额外列、受控删除的行重现、同值异期或同值异列均不能通过。投影为 None 时保留待核。
- `inspect_formula` 只核对显式提供且可追溯的两项原数相减。无法由结果倒推计算方式，不能据此断言工具调度或隐藏过程。
