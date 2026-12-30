# Fin 父子任务的逐笔回执核对

[fin_receipts.py](fin_receipts.py) 是单个父任务与一批直接子任务的只读诊断入口。`continue` 表示可交回父任务继续检查余额、权限、锁与当前状态。`review` 表示需要人工或上游补证。两个结果都不会发起调用、重新支付、重试工具或更新会话。

原 [fin_family](fin_family.md) 的汇总输入和行为保持不变。选择逐笔入口后，单凭旧汇总会暂停。仅在采集端能提供下列可信来源时，逐笔入口才有机会建议继续。

```sh
python -m agentlens.diagnosis.fin_receipts prefix.json --receipt receipt.json --head head.json --now-ms 1730000001000
```

示例时钟仅用于重放。调用方须在核对时独立获取当前时间与最新水位，不能把回执自己的时间传作当前时间。

```python
from agentlens.diagnosis.fin_receipts import diagnose_receipts

result = diagnose_receipts(prefix, receipt, head=head, now_ms=clock_ms, max_age_ms=60_000)
print(result.model_dump(mode="json"))
```

## 输入范围

- `prefix` 沿用 [匿名父子检查点](fin_family.md)。`receipt.children` 沿用同一截点的逐子绝对用量和未决数。合并完成后两侧活动子列表均为空，`head.members` 仍列出本批全部原始成员。
- `head` 是可信采集端独立提供的最新快照。`batch` 用 b 加 1 至 16 位无前导零的数字。`version` 是正整数。`cutoff_ms` 为非负毫秒数。`currency` 为 CNY 或 USD。`members` 由唯一匿名子编号组成。`prefix_sha256` 由 `prefix_digest(prefix)` 计算，取键排序、紧凑分隔、UTF-8、保留 Unicode 的 JSON 内容摘要，与磁盘文件摘要分开。
- `receipt.checkpoint`、`receipt.billing` 和 `receipt.tools` 都有 `source`、`head`、`rows`。`source` 必须等于对应的键名。三个来源必须共享同一批次、版本、截止时间、币种、成员和前缀摘要，并匹配独立最新水位。默认接受年龄 0 至 60,000 毫秒，未来或过期都暂停。
- `checkpoint.rows` 列全从开始到此截点的父子活动，含父任务派生子任务的工具次数。`billing.rows` 只列模型调用。`tools.rows` 只列派生、只读工具和写入。对照端不能从本地声明复制生成。合并后仍需完整逐笔历史，不能只送增量。

每行都含 `owner`、`request_id`、`attempt_id`、`attempt`、`kind`、`binding`、`state`。父任务是 `p`，子编号用 c 加 1 至 8 位无前导零的数字。请求、尝试、写入效果的别名分别用 r、a、w 加 1 至 16 位无前导零的数字。来源间同一实体必须映射到相同别名。`binding` 为请求内容或操作与目标绑定的 64 位小写十六进制摘要。

|kind|专有字段|核对范围|
|---|---|---|
|model|`tokens` 正整数，`fee_micros` 非负整数|逐次用量和费用，费用单位为币种的百万分之一|
|spawn|`child_id`|父任务对每个子任务派生一次|
|tool|无|只读工具的执行记录|
|write|`effect_id`|写入确认和唯一效果标识|

仅接受 `committed` 的首次尝试，`pending`、`unknown`、重试和重复身份均暂停，包括免费重传。两侧逐笔相等后，再以父子累计量核对前缀及活动子账。合并后原配额已不在前缀里，只能复核完整逐笔集合、派生关系及合并总计。操作绑定需由采集端按统一方式生成和脱敏，原始参数、注入点、目标答案及恢复结果不属于输入。

可选旧件线索 `receipt.observations` 单独配合 `children` 使用。每项为 `owner`、逻辑槽 `slot`（一个小写字母，可跟至多八位数字）、接收摘要列表 `sent`、本地结算用量 `charged_tokens` 和返回用量 `returned_tokens`。这些线索能提示重复、缺少结算或返回及用量冲突，不能代替三份来源。混用两种格式会暂停。

## 如何解读结果

`reason` 和 `evidence` 指向首个命中的检查，`member` 与 `request_id` 在能定位时给出匿名主体与请求。`missing` 列出缺少的顶层来源。通过后才给出核对过的 `fee_micros` 总计与 `currency`。非法额外字段会抛出 `InputError`，命令行拒绝不可读、重复键或未脱敏的输入，不回显原值。完整合成样例见 [专项测试](../../../tests/test_fin_receipts.py)。

来源标签和内容摘要本身无法认证来源，三份错误但相互一致的记录也可能通过。上线采集端必须保证完整记录每次尝试、独立确认写入及付款、校验最新水位，并在继续前复查是否有新活动。诊断器不验证服务方签名，不按价格表推算实付，不检查额外货币预算，也无法识别所有来源共同遗漏且没有计入前缀的活动。
