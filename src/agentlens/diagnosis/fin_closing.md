# Fin 并发子任务下一次请求的额度解释

[fin_closing.py](fin_closing.py) 独立复算一个子任务在调用模型前的预算。先在每个目标任务自己的工具返回时刻截取匿名状态。同批其他任务的状态必须来自该时点之前已确认的记录。输入不包含下一步动作、真实调用结果、回答正文或目标标签。

```sh
python -m agentlens.diagnosis.fin_closing cut.json
```

```python
from agentlens.diagnosis.fin_closing import diagnose_closing

report = diagnose_closing(prefix)
print(report.model_dump(mode="json"))
```

## 可运行的合成前缀

```json
{
  "parent": {
    "token_limit": 11001,
    "tool_limit": 10,
    "tokens_before": 1000,
    "tools_before": 0,
    "last_prompt": 500,
    "added_chars": 0
  },
  "members": [
    {"id":"c1","quota_tokens":4000,"quota_tools":4,"used_tokens":2772,"used_tools":1,"phase":"ready","unresolved":false},
    {"id":"c2","quota_tokens":4000,"quota_tools":3,"used_tokens":3500,"used_tools":1,"phase":"active","unresolved":false}
  ],
  "request": {
    "owner": "c1",
    "last_prompt": 910,
    "added_chars": 200,
    "turns_used": 3,
    "turn_limit": 7
  },
  "reported_reserve": 2001,
  "reported_parent_used": 7272
}
```

上例提示估计为 1,000，安全量为 100，最小输出为 128。目标子任务剩余 1,228，恰好达到请求线。仍须执行端另行核实锁、权限、未决状态和支付风险。

## 采集约定

- `parent` 的 token 和工具已用值截至派生开始之前。模型已返回的首轮用量计入 `tokens_before`。每派生一个子任务占一个工具位，父任务另留一个工具位。`reported_parent_used` 如有，是该切点父含子的累计量，不再加父保留。
- `members` 按分配顺序匿名编号 c1 至 cN，至少两个，填写此次派生的真实独占额度和截至切点的绝对使用量。`phase` 可为 ready、active、model_pending、completed、stopped。目标必须为 ready 且无未决操作。仅 completed 且无未决问题的成员能贡献可借额度。工具位不互借。此入口只支持首次分配后尚未发生转让的切点。
- `last_prompt` 是上一条响应中的输入 token。`added_chars` 是此后新增消息逐条按 `json.dumps(message, ensure_ascii=False)` 序列化的字符数之和。`turns_used` 是准备进入下一轮前已经执行的轮数。若实际使用经过验证的单步视图，`request.view_prompt` 应明确提供其估计输入量。不提供时按普通历史估计，不能将其视为实际执行了模型请求。
- 省略 `policy` 时使用普通保留。启用候选保留时必须给全四个布尔字段。`annual_step` 表示显式开启受控年报步骤，`binding_complete` 表示公司全集、每子唯一标的、工具权限和快照均已核实，`parent_reducible` 和 `children_reducible` 分别要求父最终核验与子证据收尾能力。调用方应从任务与执行配置独立确认这些前提。缺少任何一项时不能按缩减后的保留量分配。`reported_reserve` 可用来交叉核验实际保留。

## 计算与边界

普通规则取两种保留的较大值。一种为剩余总量的五分之一向上取整，另一种为估计的父提示加每子 128 再加 512。四个候选前提同时成立时，取普通保留与 `512 + 128 × 子任务数` 中较小者。剩余按顺序均分，余数给顺序靠前的成员。分配差一、余数错位、重复计入父保留都要求复核。

每次请求最低预算为估计提示、安全量和最少 128 个输出 token。安全量取 64 与提示量的十分之一向上取整中较大者。可借余量若覆盖不了全部缺口，不发生部分转让。`projected_transfer` 只给出规则允许的候选数量，模块不写入任何余额。`parent_known_remaining` 不包含尚未返回的后续用量，它也不能直接发给某个子任务。

`standard_minimum_parent_limit` 固定这个请求的已知历史，不借用额度，按普通均分规则反求单个目标所需的父总额。多个子任务来自同一派生时，可取各自最低总额的最大值作为静态参考。该数值仍未涵盖后续答案质量、工具和轮次以外的限制。`gate` 区分 fits、blocked、unknown。即使 fits 也没有自动重试权限。增量实付未知，未确认的首笔请求请使用 [结算与未决入口](fin_settlement.md)。更多边界见 [专项测试](../../../tests/test_fin_closing.py)。
