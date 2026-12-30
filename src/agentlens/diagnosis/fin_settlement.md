# Fin 结算导入与未决请求核查

[结算模块](fin_settlement.py) 在 [响应核对](fin_response.md) 之上比较单个静态归档的本地计量与另行取得的结算清单。[预占核对](fin_settlement_limits.py) 复算批次保护上限。两者都只读，不发送请求、不取消预占、不操作资金。所有结果都带 `can_resume=false`。

## 已关闭的位置

从 AgentLens 环境运行。任务目录及其父级的 campaign.sqlite 沿用响应核对约定。

```sh
python -m agentlens.diagnosis.fin_settlement campaign/task
python -m agentlens.diagnosis.fin_settlement campaign/task --statement normalized.json --anchor trust.json --now-ms 1770000000000
```

第二行的毫秒数仅为重放示例。调用方须从独立时钟传入实际核验时点。默认允许观察和导出截点距当前最多 86,400,000 毫秒，可用 `--max-age-ms` 调整。仅有本地计量或 API 返回时，`billing` 保留 `unknown`，`settled_nano` 为空。

```python
from pathlib import Path

from agentlens.diagnosis.fin_response_io import load_position
from agentlens.diagnosis.fin_settlement import diagnose_settlement, load_charges

folder = Path("campaign/task")
data = load_position(folder)
check = diagnose_settlement(data.prefix, data.receipt, load_charges(folder))
print(check.model_dump(mode="json"))
```

`estimated_nano` 是本地按定价估算的金额，`recorded_nano` 是保护账本登记的金额。二者分别取自 estimated 与 charged。所有金额都用人民币的十亿分之一作为整数单位，不能将浮点费用直接传入。独立逐笔核对以本地 estimated 为比较基准，必须逐笔相同。折扣、舍入、退款和外币需要另行处理，不自动抵消差额。

## 结算清单与独立来源

只接收已在可信采集端规范化的单位置 JSON。导入者须先从独立渠道核实出具方、账户、导出范围、最终状态及文件摘要。调用方提供两份来自独立渠道的输入。模块本身不连接供应商，不验证签名或账户权限。把同一文件的数据复制成受信信息无法证明来源。

|输入|字段和约束|
|---|---|
|两份共有|`kind` 为 external 或 fixture，`issuer_sha` 与 `account_sha` 为预先约定的主体摘要，三项须逐项一致|
|trust.json|`file_sha` 为已独立核验的规范清单字节 SHA-256，`observed_ms` 为可信核验时点。它不能早于导出截点|
|normalized.json|`schema_id` 为 fin.statement.v1，`currency` 为 CNY，`units_per_cny` 为 1000000000。`opened_ms`、`closed_ms` 须覆盖全部本地请求，`final` 为 true，`count` 与 `total_nano` 对应实际行数与总计|
|清单范围|`scope_sha` 为 `response_scope(response_ids)`，参数为该位置每个响应 ID 的小写十六进制 SHA-256 摘要。函数按字符串排序、序列化为紧凑 JSON 数组后再做 SHA-256|
|清单 rows 中每一行|`transaction_sha`、`response_sha` 为唯一交易和响应摘要。`state` 为 posted、pending、unknown、refunded、voided 或 disputed。`posted_ms` 与 `amount_nano` 为整数，缺项以 null 表示。仅完整的 posted 行能匹配|

所有摘要采用小写十六进制。每笔服务响应只接受一条独立交易。免费调用同样要有明确的零额行。重复交易、重复扣款、错绑 ID、逐笔金额不符、错误币种、跨账户或越过时间范围都会阻止匹配。状态未定、退款和争议均需核查。来源受信且所有行匹配时，外部清单可返回 `billing="matched"` 和 `decision="archive_only"`。受控夹具用 `kind="fixture"`，即使一致也保持 `billing="unknown"`。遇到格式错误、未知内容或原始文件损坏，返回异常判断或抛出 `InputError`，不得以程序退出码代替核对结论。

## 未决请求与恢复

`diagnose_open_request(data.prefix, data.receipt, load_charges(folder))` 只处理首个模型意图已保存、父会话停在 model_pending、没有子会话或工具活动、没有服务端响应且仍有一笔未释放预占的情况。它核对路由、时间、位置、请求摘要与账表的空值，不推断请求是否送达。`held_nano` 是本地仍需保留的额度。其他未决形态一律转人工复核。

`recovery` 将 `hold`、`preserve_stop`、`preserve_completion` 分开。后两项表示保留现有停止或完成状态。已停止的位置可能有完整的 API 响应而仍未完成任务。财务核对、答案正确性、写入效果和可执行恢复是不同问题。

## 批次预占检查

`check_reservations(rows, cap_nano=..., max_active=2, halted=False)` 读取同一账本的 `call`、`position`、`started_us`、`ended_us`、`reserved_nano`、`recorded_nano`、`state`。起止时间使用整数微秒，金额仍用十亿分之一元。未决行为 pending 且结束时刻和登记金额均为空，已确认的本地行用 settled。时间相同时先预占再释放。并发数、跨位置重叠、重复编号、超出上限或未知状态都要复核。遇到冲突时只报告截至首个冲突的局部计数。多批共用一个总额度时，须先从下一批可用上限中扣除未决批次的完整预占，不能直接相加各批名义上限。

[单元测试](../../../tests/test_fin_settlement.py) 在内存里构造示例字段，覆盖无独立凭据、模拟与外部导入协议、零额与重复、未决和并发临界值。
