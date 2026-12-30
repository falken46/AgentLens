# 财务交付与精度检查

`inspect_delivery` 只检查最终文本与调用方提供的独立观测，无需模型、工具或会话库。适用于按六位企业代码排列的 JSON 表格。以下合成报告把一个比率截断了。

```python
from decimal import Decimal

from agentlens.checks.fin_delivery import DeliverySpec, inspect_delivery

spec = DeliverySpec(codes=("000001",), value_fields=("value",), unit="%")
facts = {"000001": {"value": Decimal("10.998614")}}
answer = '{"rows":[{"code":"000001","value":10.99}],"unit":"%"}'
result = inspect_delivery(answer, spec, facts)
assert result.format_ok and not result.content_ok
assert result.problem == "numeric_mismatch"
assert result.numbers[0].expected == Decimal("11.00")
assert result.numbers[0].error == Decimal("0.008614")
```

| 输出 | 解读 |
| --- | --- |
| `status` | `pass` 通过，`fail` 有可证实的不合规，`review` 证据不足或排名无法唯一确定 |
| `format_ok` | 检查单个无围栏对象、字段、代码、数值类型和显示位数。每家公司只出现一次 |
| `content_ok` | 分开核对数值、精确年份、指标、单位、趋势与排名。不能可靠核对时为 `None` |
| `precision_ok` | 金额或比率是否以约定小数位展示并且在绝对误差范围内。年份另核，缺依据时可为 `None` |
| `numbers` 和 `issues` | 指明具体字段、原数、期望显示值、实际误差以及失败或待查原因 |

原始观测传整数或 `Decimal`。从 JSON 读原数时建议使用 `parse_float=Decimal`，浮点输入不会视作精确依据。默认保留两位并按原单位对未舍入原数比较，误差绝对值不超过 0.00500001。期望显示值用四舍五入计算，恰在容许区间内时按约定容差判定。更改 `places` 时应同时明确 `tolerance`。首尾趋势与排名使用未舍入的原值，原值相同且没有明确判定规则时保留待查。

可通过 `year_fields` 声明须精确相等的整数字段，`trend=("2021", "2022")` 指定两列的“上升”或“下降”，`Ranking("higher", "2022", "max")` 指定顶层胜出代码。字段名及主体必须来自可信任务定义。重复键、非有限数、字符串代替数字和科学计数法不符合此定点格式。

`has_tool_markup` 用于区分裸露的调用结构与常见引用。仅含引用的自由文本也不满足严格 JSON 交付要求。检测器不执行正文，不据此认定工具是否运行，也不核查调度、参考来源是否真实、任意自然语言中的全部引用或承诺。
