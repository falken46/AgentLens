# Fin 父子会话的响应级核对

[fin_response.py](fin_response.py) 核对已经归档的 Fin 单层父子会话。它回答请求尝试、实际 API 响应、工具审计和终态计数是否相符。服务商的最终扣款、外部写入结果和当前可否恢复不在证据范围内。所有输出都保留 `billing="unknown"`、`can_resume=false` 和 `decision="review"`。

## 读取一份原生归档

[fin_response_io.py](fin_response_io.py) 将已完成的单个任务目录投影成匿名数据。示例使用本地路径，不需要模型客户端。

```python
from pathlib import Path

from agentlens.diagnosis.fin_response import diagnose_response
from agentlens.diagnosis.fin_response_io import load_position
from agentlens.diagnosis.fin_recovery import InputError

try:
    data = load_position(Path("campaign/task"))
    result = diagnose_response(data.prefix, data.receipt)
except InputError:
    print("原件不完整、已变化或不符合契约，需人工核查")
else:
    print(result.model_dump(mode="json"))
```

也可用 `load_position(path, include_provider=False)` 单独提取执行侧，完全跳过服务响应目录。两次读取的 `prefix` 必须相同才适合比较。对于已生成、受控的匿名 JSON，可运行下面的命令。

```sh
python -m agentlens.diagnosis.fin_response prefix.json
python -m agentlens.diagnosis.fin_response prefix.json --receipt receipt.json
```

## 文件与字段

以下路径相对于示例中的 `campaign/task`。适配器只查询所选任务的计量行，按 `task` 目录名定位。会话库必须是已关闭、没有未合并写前日志的静态快照。生产端有其他工具、账表或事件定义时，应先验证投影契约。

|原件|核对内容|
|---|---|
|`attempts/{call}.json`|发送意图，含 call、逻辑请求、尝试号、会话、轮次、事件序号、请求摘要和起始时间。当前契约只接收 attempt=1、attempt_id 等于 call 的十进制文本|
|`../campaign.sqlite`|本地计量行的请求摘要、响应 ID、起止时间、状态及输入、输出、缓存命中 token。settled 仅指本地已登记|
|`provider/{call}.json`|原始响应中的 id、模型和 usage，接收时间，以及采集端保存的请求绑定。可选 x-request-id 另计，不能用响应 id 代填|
|`traces/*.jsonl`|只接受一份家庭日志。按会话、turn、seq 验证请求和响应、工具提议与执行、派生起止和归档边界|
|`sessions.db`|按 v2 字段顺序重新核对跨表校验和、终态及累计量，按会话和结束事件序号关联 audit_log 的工具标识、工具名和结果|
|`checkpoint.json`|核对独立导出时刻、本任务最大 call、完整 trace 摘要和条数，以及逐会话成员、phase、turn、event_seq、版本和校验和|

投影只保留主体别名、局部序号、毫秒时间、摘要、计量和类型。`p` 代表父会话，`c1` 等代表子会话。`prefix` 包含 attempts、meter、events、audit、database、checkpoint、trace_sha。`receipt` 只含 replies。文件缺失不能从另一份记录补造。`sources` 存输入文件内容摘要与任务计量投影摘要。原始响应 ID、正文、消息与工具参数都不输出。摘要可用于关联，仍应按内部实验资料管理。

## 判断与限制

- `matched` 表示上述记录可对齐，`confirmed_tokens` 是逐次输入和输出之和，父累计量已包含子用量，禁止再次相加。失败或拒绝的工具若如实留痕也可以核对成功。`tools` 计结束事件，`started_tools` 计有开始记录的操作，`failed_tools` 包含未启动即拒绝的 `rejected_tools`。
- `incomplete` 表示缺少关键证据。`conflict` 表示身份、计量、状态、时间或成员冲突，或超出了支持的范围。`reason`、`field`、`owner` 和 `call` 指向首个问题。缺失来源或已识别的不一致不会回报完整 token 总计。遇到不可解析原件、重复键、未知投影字段或会话库校验失败时，调用方须处理 `InputError`。
- 只支持真实开始的 `spawn_subagent` 和 `query_financials`，以及未开始即遭拒绝的提议。工具结果同一执行路径的两处记录可交叉检查，无法证明外部写入。终态必须是 completed 或 stopped。事件水位后只接受同轮的重开观察事件，不使用其判定内容。
- 请求尝试记录是发送意图。请求绑定由采集端在响应落盘时附上，响应 ID 与 usage 取自实际返回。计量库和事件也会使用该响应，两者没有独立支付证明。归档内一致的内容摘要不能验证来源真实性，也不能排除共同漏录、整体回退或截点之后的新活动。诊断不读取实时时钟，不替代独立最新版本、权限、预算、执行锁和账单核验。

可复现实例见 [专项测试](../../../tests/test_fin_response.py)。原有 [汇总诊断](fin_family.md) 和 [逐笔凭据诊断](fin_receipts.md) 的入口及语义保持不变。
